"""12-11 새벽: 미국장 중 열린 시장(미국)에 구독 종목이 없고 닫힌 국내 종목만 구독돼, 체결이 안 와 8초마다 재연결을 1시간 넘게 반복."""
import asyncio
import time

from broker.toss_client import TossClient
from config.settings import Settings


def _client(kr_open, us_open):
    c = TossClient(Settings(), trading_enabled=False)
    c.register("KR", is_market_hours=lambda: kr_open)
    c.register("US", is_market_hours=lambda: us_open)
    return c


def test_ticks_expected_only_for_open_market_with_codes():
    c = _client(kr_open=False, us_open=True)
    c._desired["KR"] = ["005930"]
    assert not c._ticks_expected()                 # 국내 종목만 구독인데 국내는 닫힘 → 조용한 게 정상
    c._desired["US"] = ["AAPL"]
    assert c._ticks_expected()


async def test_watchdog_backs_off_when_reconnects_stay_quiet():
    c = _client(kr_open=False, us_open=True)
    c._desired["US"] = ["THIN"]
    c.api.ws_stale_s = 0.05
    for want in (1, 2, 3):
        c.conn.last_msg_mono = time.monotonic()
        await asyncio.wait_for(c._ws_watchdog(c._token_version), 5)
        assert c._stale_streak == want
    c.handle_frame({"type": "message", "topic": "trade:us:THIN", "data": {"price": "1", "volume": "1"}})
    # 12-29: 예전에는 체결 하나로 바로 원래 기준(8초)으로 돌아가, 거래가 뜸한 종목만 구독된 밤에 다시 붙기를 되풀이했다
    assert c._stale_streak == 3                    # 체결 하나로는 그대로 (tests/test_ws_sparse_ticks_1229.py)
