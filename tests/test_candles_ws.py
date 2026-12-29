"""봉 집계 경계, 호가단위, WS 재연결 시 구독 복구 테스트."""
import asyncio
import json
from datetime import datetime

from aiohttp import web

from broker.toss_client import TossClient
from core.clock import KST
from core.models import Tick
from core.ticks import add_ticks, round_to_tick, tick_size
from market_data.candle_builder import CandleBuilder, floor_time


def T(h, m, s=0, ms=0):
    return datetime(2026, 12, 7, h, m, s, ms * 1000, tzinfo=KST)


# ---------------------------------------------------------------- 봉 경계
def test_one_and_five_minute_boundaries():
    cb = CandleBuilder(grace_s=2)
    closed1, closed5 = [], []
    cb.on_close.append(lambda s, c: closed1.append(c))
    cb.on_close5.append(lambda s, c: closed5.append(c))
    cb.on_tick(Tick("A", 100, 10, T(9, 4, 0)))
    cb.on_tick(Tick("A", 105, 5, T(9, 4, 59, 999)))   # 같은 분
    assert not closed1
    cb.on_tick(Tick("A", 103, 7, T(9, 5, 0)))         # 새 분 & 새 5분 구간
    assert len(closed1) == 1 and len(closed5) == 1
    c = closed1[0]
    assert (c.open, c.high, c.low, c.close, c.volume) == (100, 105, 100, 105, 15)
    assert c.start == T(9, 4) and c.closed
    assert closed5[0].start == T(9, 0)
    ser = cb.get("A")
    assert ser.cur1.start == T(9, 5) and ser.cur5.start == T(9, 5)
    assert abs(ser.vwap - (100 * 10 + 105 * 5 + 103 * 7) / 22) < 1e-9


def test_timer_closes_bar_without_ticks():
    cb = CandleBuilder(grace_s=2)
    closed = []
    cb.on_close.append(lambda s, c: closed.append(c))
    cb.on_tick(Tick("A", 100, 1, T(9, 10, 30)))
    cb.on_timer(T(9, 11, 1))
    assert not closed            # grace 2초 전
    cb.on_timer(T(9, 11, 2))
    assert len(closed) == 1 and closed[0].start == T(9, 10)
    cb.on_tick(Tick("A", 101, 1, T(9, 11, 5)))   # 이미 확정된 봉은 다시 닫히지 않음
    assert len(closed) == 1


def test_floor_time_5m():
    assert floor_time(T(9, 59, 59), 5) == T(9, 55)
    assert floor_time(T(10, 0, 0), 5) == T(10, 0)


def test_seed_and_rvol():
    cb = CandleBuilder()
    now = T(9, 3, 20)
    bars = [{"t": T(9, i), "o": 100, "h": 101, "l": 99, "c": 100, "v": 100} for i in range(0, 4)]
    cb.seed_today("A", bars, now)
    s = cb.get("A")
    assert len(s.bars1) == 3        # 진행 중인 09:03 봉은 제외
    assert s.cum_vol == 300
    hist = [[{"t": T(9, i), "v": 50} for i in range(0, 4)]]
    cb.set_history_profile("A", hist)
    assert abs(s.rvol(now) - 300 / (150 + 50 * 20 / 60)) < 1e-9   # 과거 09:03:20 까지: 끝난 3분 150 + 지금 분의 20초만큼
    assert abs(s.rvol(T(9, 3, 0)) - 300 / 150) < 1e-9             # 봉이 막 끝난 때: 같은 3분끼리


# ---------------------------------------------------------------- 호가단위
def test_tick_sizes():
    assert tick_size(1_999) == 1 and tick_size(2_000) == 5
    assert tick_size(19_990) == 10 and tick_size(20_000) == 50
    assert tick_size(199_900) == 100 and tick_size(200_000) == 500
    assert tick_size(600_000) == 1_000
    assert tick_size(3_000, "ETF") == 5
    assert round_to_tick(20_030, "down") == 20_000
    assert round_to_tick(20_030, "up") == 20_050
    assert add_ticks(19_990, 1) == 20_000
    assert add_ticks(20_000, 1) == 20_050
    assert add_ticks(20_000, -1) == 19_990


# ---------------------------------------------------------------- WS 재연결
class FakeToss:
    """토큰 / 계좌 / WS 를 흉내 내는 로컬 서버. 첫 연결은 선언을 받은 뒤 강제로 끊는다."""

    def __init__(self):
        self.declarations: list[list] = []
        self.connections = 0
        self.tokens = 0

    def app(self):
        a = web.Application()
        a.router.add_post("/oauth2/token", self.token)
        a.router.add_get("/api/v1/accounts", self.accounts)
        a.router.add_get("/ws/v1", self.ws)
        return a

    async def token(self, req):
        self.tokens += 1
        return web.json_response({"access_token": f"tok{self.tokens}", "token_type": "Bearer", "expires_in": 86400})

    async def accounts(self, req):
        return web.json_response({"result": [{"accountNo": "1", "accountSeq": 3, "accountType": "BROKERAGE"}]})

    async def ws(self, req):
        assert req.headers["Authorization"].startswith("Bearer tok")
        ws = web.WebSocketResponse()
        await ws.prepare(req)
        self.connections += 1
        conn = self.connections
        async for m in ws:
            if m.data == "PING":
                await ws.send_str('{"type":"pong"}')
                continue
            decl = json.loads(m.data)
            self.declarations.append(decl)
            subs = [f"{d['type']}:{c}" for d in decl if "type" in d for c in d["codes"]]
            await ws.send_str(json.dumps({"type": "subscriptions", "subscribed": subs, "rejected": []}))
            await ws.send_str(json.dumps({"type": "message", "topic": "trade:kr:005930",
                                          "data": {"price": "71000", "volume": "3",
                                                   "timestamp": "2026-12-07T10:00:00.000+09:00"}}))
            if conn == 1:
                await ws.send_str(json.dumps({"type": "error", "error": {"code": "server-shutdown"}}))
                await ws.close()
                break
        return ws


async def test_ws_reconnect_restores_subscriptions(settings, unused_tcp_port):
    fake = FakeToss()
    runner = web.AppRunner(fake.app())
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", unused_tcp_port)
    await site.start()
    settings.api.rest_base = f"http://127.0.0.1:{unused_tcp_port}"
    settings.api.ws_url = f"ws://127.0.0.1:{unused_tcp_port}/ws/v1"
    settings.secrets.client_id, settings.secrets.client_secret = "id", "secret"
    client = TossClient(settings, trading_enabled=True)
    ticks, reconnected = [], asyncio.Event()

    async def on_rec():
        reconnected.set()

    client.on_tick = ticks.append
    client.on_reconnected = on_rec
    await client.set_tick_subscriptions(["005930", "000660"])
    try:
        await client.start()
        await asyncio.wait_for(reconnected.wait(), 8)
        for _ in range(50):
            if len(fake.declarations) >= 2:
                break
            await asyncio.sleep(0.05)
    finally:
        await client.close()
        await runner.cleanup()
    assert fake.connections >= 2 and client.conn.reconnects >= 1
    first, second = fake.declarations[0], fake.declarations[1]
    strip = lambda d: [x for x in d if "type" in x]
    assert strip(first) == strip(second)                       # 재연결 후 같은 구독 전체를 재선언
    assert {"type": "trade:kr", "codes": ["005930", "000660"]} in strip(second)
    assert {"type": "personal:order", "codes": ["3"]} in strip(second)
    assert ticks and ticks[0].symbol == "005930" and ticks[0].price == 71000.0
