"""12-29: 개장 순간의 오류 셋. (1) 09:00:00 마다 실시간 연결이 다시 붙음 (2) 미국 개장 전 토큰을 2초에 세 번 발급
(3) 정규장 전 거래량이 오늘 누적에만 들어가 RVOL 이 부풀려짐. 그리고 신호가 막힌 까닭을 잠금이 가리던 것."""
import asyncio
import time
from datetime import datetime, timedelta

from broker.toss_client import TossClient
from config.settings import Settings
from core.clock import KST
from core.models import Tick
from execution.risk_manager import LOCK_REASON
from market_data.candle_builder import CandleBuilder


# ------------------------------------------------------------------ 실시간 연결
def _client():
    st = {"kr": False}
    c = TossClient(Settings(), trading_enabled=False)
    c.register("KR", is_market_hours=lambda: st["kr"])
    c._desired["KR"] = ["005930"]
    return c, st


def test_no_reconnect_at_the_open_but_silence_after_it_is_found():
    c, st = _client()
    c.conn.last_msg_mono = 1000.0
    assert not c._stale_now(1023.0)                       # 개장 전: 23초 조용함 (정상)
    st["kr"] = True
    assert not c._stale_now(1023.5)                       # 09:00:00 예전엔 여기서 바로 다시 붙었다
    assert not c._stale_now(1023.5 + c.api.ws_stale_s - 0.5)
    assert c._stale_now(1023.5 + c.api.ws_stale_s + 0.5)   # 개장 뒤로도 계속 조용하면 정말 끊긴 것


def test_silence_is_counted_from_when_a_symbol_is_added():
    c, st = _client()
    st["kr"] = True
    c._desired["KR"] = []
    c.conn.last_msg_mono = 1000.0
    assert not c._stale_now(1500.0)
    c._desired["KR"] = ["005930"]
    assert not c._stale_now(1501.0) and not c._stale_now(1505.0)
    assert c._stale_now(1501.0 + c.api.ws_stale_s + 1)


# ------------------------------------------------------------------ 토큰
class _Resp:
    status = 200

    async def __aenter__(self):
        await asyncio.sleep(0.01)
        return self

    async def __aexit__(self, *a):
        return False

    async def json(self, content_type=None):
        return {"access_token": "t", "expires_in": 86400}


class _Ses:
    def __init__(self):
        self.n = 0

    def post(self, *a, **k):
        self.n += 1
        return _Resp()


async def test_engines_asking_together_get_one_new_token():
    c = TossClient(Settings(), trading_enabled=False)
    c.secrets.client_id, c.secrets.client_secret = "a", "b"
    c._session = _Ses()
    c._token, c._token_exp, c._token_version = "old", time.time() + 3600, 1      # 1시간 남음
    await asyncio.gather(*(c.ensure_token(min_left=8 * 3600) for _ in range(3)))
    assert c._session.n == 1 and c._token_version == 2
    await c.ensure_token(min_left=8 * 3600)                  # 이미 새것
    assert c._session.n == 1
    await c.ensure_token(force=True)                         # 토큰이 거절됐을 때의 강제 발급은 그대로
    assert c._session.n == 2


# ------------------------------------------------------------------ 정규장 전 거래량
DAY = datetime(2026, 12, 28, 0, 0, tzinfo=KST)


def _at(h, m, s=0):
    return DAY + timedelta(hours=h, minutes=m, seconds=s)


def _builder(open_at=True):
    b = CandleBuilder()
    if open_at:
        b.open_at = lambda ts: _at(9, 0)
    return b


def test_premarket_ticks_stay_out_of_volume_vwap_and_day_range():
    b = _builder()
    b.on_tick(Tick("A", 12_000.0, 50_000, _at(8, 58)), 1.0)
    b.on_tick(Tick("A", 12_100.0, 50_000, _at(8, 59)), 2.0)
    b.on_tick(Tick("A", 10_000.0, 100, _at(9, 0, 1)), 3.0)
    b.on_tick(Tick("A", 10_100.0, 100, _at(9, 1, 1)), 4.0)
    s = b.get("A")
    assert s.cum_vol == 200 and s.day_high == 10_100 and s.day_low == 10_000
    assert [c.start.strftime("%H:%M") for c in s.pre1] == ["08:58", "08:59"]
    assert [c.start.strftime("%H:%M") for c in s.bars1] == ["09:00"]
    assert abs(s.vwap - 10_050) < 1e-6
    ch = b.chart_payload("A")
    assert len(ch["bars"]) == 4                              # 차트에는 정규장 전 봉도 그대로 보인다


def test_seed_from_rest_bars_matches_ticks():
    b = _builder()
    bars = [{"t": _at(8, 50 + i), "o": 12_000, "h": 12_000, "l": 12_000, "c": 12_000, "v": 9_000} for i in range(10)] \
        + [{"t": _at(9, i), "o": 10_000, "h": 10_000, "l": 10_000, "c": 10_000, "v": 100} for i in range(5)]
    b.seed_today("A", bars, _at(9, 5))
    s = b.get("A")
    assert s.cum_vol == 500 and len(s.bars1) == 5 and len(s.pre1) == 10 and abs(s.vwap - 10_000) < 1e-6
    assert s.day_high == 10_000


def test_without_an_open_time_nothing_is_dropped():
    b = _builder(open_at=False)
    b.on_tick(Tick("A", 12_000.0, 500, _at(8, 58)), 1.0)
    b.on_tick(Tick("A", 10_000.0, 100, _at(9, 0, 1)), 2.0)
    assert b.get("A").cum_vol == 600


# ------------------------------------------------------------------ 막힌 까닭
def test_lock_still_blocks_and_is_only_skipped_when_asked(settings, clock):
    from core.clock import Phase
    from execution.portfolio import Portfolio
    from execution.risk_manager import RiskManager
    r = RiskManager(settings, Portfolio(settings), clock)
    r.manual_pause = False
    r.armed = True
    r.live_lock = lambda: True
    assert r.entry_block("A", Phase.TRADING, False) == LOCK_REASON
    assert r.entry_block("A", Phase.TRADING, False, skip_hold=True) != LOCK_REASON
    r.live_lock = lambda: False
    r.auto_hold = "관망"
    assert r.entry_block("A", Phase.TRADING, False) == "관망"
