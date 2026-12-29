"""12-29 미국장 (PC 1.1.189 기록): 실시간 연결이 00:22~05:46 사이 426번 다시 붙었다 (간격 중앙값 19.5초, 최소 9.3초).

그날 본 감시 종목은 개장 직후 3분 말고는 비어 있었고, 동전주 탭의 감시 종목 1~3개(XRX 등)만 구독돼 있었다.
시간대별로 동전주 감시 종목이 평균 1.0개일 때 170번, 2.5개일 때 8번: 체결이 뜸할수록 더 자주 다시 붙었다.
원인: '8초 동안 아무것도 안 오면 끊긴 것'으로 보는 감시가, 체결이 하나 오면 바로 8초 기준으로 돌아갔다
→ 체결 하나 · 8초 조용 · 다시 붙음을 되풀이. 다시 붙을 때마다 엔진 다섯이 주문·잔고를 다시 맞췄다.
"""
import asyncio

from broker.toss_client import TossClient
from config.settings import Settings

TICK = {"type": "message", "topic": "trade:us:XRX", "data": {"price": "1", "volume": "1"}}


def _client(us_open=True, codes=("XRX",)):
    state = {"us": us_open}
    c = TossClient(Settings(), trading_enabled=False)
    c.register("KR", is_market_hours=lambda: False)
    c.register("US", is_market_hours=lambda: state["us"])
    c._desired["US"] = list(codes)
    return c, state


def _run(c, ticks_at, seconds, use_old=False):
    """1초마다 감시를 돌리며, ticks_at 시각(초)에 체결이 온 것으로 친다. 다시 붙은 횟수를 돌려준다."""
    n = 0
    c.conn.last_msg_mono = 0.0
    c._stale_streak = 0
    ticks = sorted(ticks_at)
    i = 0
    for t in range(1, seconds + 1):
        now = float(t)
        while i < len(ticks) and ticks[i] <= now:
            c.conn.last_msg_mono = float(ticks[i])
            if use_old:
                c._stale_streak = 0                      # 예전 규칙: 체결이 오면 바로 원래 기준으로
            else:
                c._tick_seen(float(ticks[i]))
            i += 1
        if use_old:
            limit = c.api.ws_stale_s * (2 ** min(c._stale_streak, 4))
            stale = c._ticks_expected() and now - c.conn.last_msg_mono > limit
            if stale:
                c._stale_streak += 1
        else:
            stale = c._stale_now(now)
        if stale:
            n += 1
            c.conn.last_msg_mono = now + 0.5             # 다시 붙으면 구독 응답이 온다
    return n


def test_one_thin_symbol_no_longer_reconnects_all_night():
    # 거래가 뜸한 종목 하나: 12초에 한 번꼴로 체결 (8초 기준보다 뜸함) → 한 시간
    ticks = list(range(5, 3600, 12))
    c, _ = _client()
    old = _run(c, ticks, 3600, use_old=True)
    c, _ = _client()
    new = _run(c, ticks, 3600)
    assert old >= 150                                    # 예전: 시간당 150번 넘게 (PC 기록의 가장 심한 시간대가 170번)
    assert new <= 2 and c._stale_streak >= 1             # 지금: 처음 한두 번 뒤로는 기준이 늘어난 채 유지


def test_gappy_feed_settles_instead_of_flapping():
    # 체결 간격이 들쭉날쭉 (5~50초) → 기준이 그 간격을 덮을 때까지만 다시 붙는다
    import random
    rnd = random.Random(7)
    t, ticks = 0, []
    while t < 7200:
        t += rnd.choice((5, 9, 14, 20, 33, 50))
        ticks.append(t)
    c, _ = _client()
    old = _run(c, ticks, 7200, use_old=True)
    c, _ = _client()
    new = _run(c, ticks, 7200)
    assert old >= 100 and new <= 4


def test_dead_feed_is_still_detected_and_retried():
    # 체결이 아예 끊기면: 8초 뒤에 알아채고, 그 뒤 16 · 32 · 64 · 128초 간격으로 다시 붙어 본다 (예전과 같다)
    c, _ = _client()
    assert _run(c, [1, 2, 3], 12) == 1                   # 마지막 체결 3초 → 8초 넘긴 12초에 첫 재연결
    c, _ = _client()
    n_new = _run(c, [1, 2, 3], 900)
    c2, _ = _client()
    n_old = _run(c2, [1, 2, 3], 900, use_old=True)
    assert n_new == n_old and n_new >= 8                 # 끊긴 채로는 예전과 똑같이 계속 다시 붙어 본다
    assert c._stale_streak == c.STALE_MAX                # 기준은 128초에서 더 늘지 않는다


def test_dense_ticks_step_back_to_the_normal_limit():
    c, _ = _client()
    c._stale_streak = 4
    now = 1000.0
    for k in range(c.DENSE_TICKS - 1):
        c._tick_seen(now + k * 0.01)
    assert c._stale_streak == 4                          # 1분 안에 200건이 되기 전에는 그대로
    c._tick_seen(now + 2.0)
    assert c._stale_streak == 3                          # 촘촘히 오면 한 단계씩
    for k in range(3 * c.DENSE_TICKS):
        c._tick_seen(now + 3.0 + k * 0.01)
    assert c._stale_streak == 0                          # 활발한 장에서는 몇 초 만에 원래 기준(8초)으로
    for k in range(1000):
        c._tick_seen(now + 20 + k * 0.01)
    assert c._stale_streak == 0


def test_sparse_ticks_never_count_as_dense():
    c, _ = _client()
    c._stale_streak = 3
    for k in range(2000):                                # 2초에 한 번씩 2,000건 (한 시간 남짓): 1분 창에는 30건뿐
        c._tick_seen(100.0 + k * 2.0)
    assert c._stale_streak == 3
    c.handle_frame(TICK)                                 # 실제 수신 경로로 와도 같다
    assert c._stale_streak == 3


def test_limit_returns_to_normal_when_the_market_closes():
    c, state = _client()
    c.conn.last_msg_mono = 0.0
    assert not c._stale_now(500.0)                       # 체결이 와야 하는 상태가 된 때(500)부터 센다
    for _ in range(7):
        c.conn.last_msg_mono = 0.0
        assert c._stale_now(1000.0)
    assert c._stale_streak == c.STALE_MAX                # 4 에서 멈춘다 (줄어들 수 있게)
    state["us"] = False
    assert not c._stale_now(2000.0) and c._stale_streak == 0     # 장이 닫히면 다음 장은 8초부터
    state["us"] = True
    c.conn.last_msg_mono = 0.0
    c._desired["US"] = []
    assert not c._stale_now(3000.0)                      # 구독 종목이 없으면 조용한 게 정상 (12-11)


async def test_watchdog_uses_the_rule_and_records_why():
    c, _ = _client()
    c.api.ws_stale_s = 0.05
    c.conn.last_msg_mono = 0.0
    await asyncio.wait_for(c._ws_watchdog(c._token_version), 5)
    assert c._stale_streak == 1 and "동안 없음" in c.drop_reason and c.conn.last_error.startswith("stale")
    c._token_version += 1
    await asyncio.wait_for(c._ws_watchdog(c._token_version - 1), 5)
    assert c.drop_reason == "접근 토큰이 바뀜"


async def test_engine_log_says_why_it_reconnected():
    """기록만 보고도 왜 다시 붙었는지 알 수 있게 (12-29 에는 까닭이 남지 않아 일지와 맞춰 보며 추정해야 했다)."""
    import engine as E

    class Md:
        last_drop = "체결·응답이 9초 동안 없음 (기준 8초)"

    seen = []

    marked = []

    class Fake:
        md = Md()

        class candles:                                      # noqa: N801
            class _S:
                def mark_gap(self, now):
                    marked.append(now)
            series = {"XRX": _S()}

        class clock:                                        # noqa: N801
            @staticmethod
            def now():
                return "지금"

        class om:                                          # noqa: N801
            @staticmethod
            def active_orders():
                return []

        class rec:                                         # noqa: N801
            @staticmethod
            async def run():
                seen.append("rec")

        def log(self, level, msg, tag):
            seen.append((level, msg, tag))
    await E.Engine._on_ws_reconnected(Fake())
    assert seen[0] == ("warn", "WebSocket 재연결 — 구독 재등록 및 주문 상태 재동기화 (까닭: 체결·응답이 9초 동안 없음 (기준 8초))", "ws")
    assert marked == ["지금"]                                   # 끊긴 동안 빠진 체결은 봉이 끝날 때 토스 분봉으로 채운다
    assert seen[1] == "rec"
