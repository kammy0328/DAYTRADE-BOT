"""12-24 점검: 허용 IP 차단 중(12-23 16:00~20:56 KST) '지수 표시값 조회 실패' INFO 가 지수 4개 × 엔진마다
5분에 한 번씩 찍혀 5시간 동안 960줄이 쌓였다. 12-23 에 고친 RepeatWarn 은 WARNING 만 다뤄 이 INFO 줄은 빠져 있었다.
화면 카드용 조회라 매매와 상관없으므로 같은 실패는 처음 한 번 + 30분에 한 번만 남긴다. 성공하면 다시 처음부터 센다.
"""
import logging
from datetime import datetime, timedelta
from types import SimpleNamespace
from zoneinfo import ZoneInfo

from broker.base_client import BrokerError
from config.settings import RegimeSettings
from core.repeat_log import RepeatWarn
from market_data.regime_filter import RegimeFilter

KST = ZoneInfo("Asia/Seoul")


class Clock:
    def __init__(self, t):
        self.t = t

    def now(self):
        return self.t


class FailMD:
    async def get_index_daily(self, sym, n):
        raise BrokerError(403, "access_denied", "IP address not allowed")


async def test_display_failure_not_spammed(caplog):
    s = SimpleNamespace(regime=RegimeSettings(indices=["KOSPI", "KOSDAQ"]), market="KR")
    clk = Clock(datetime(2026, 12, 23, 16, 0, tzinfo=KST))
    rf = RegimeFilter(s, FailMD(), None, clk)
    with caplog.at_level(logging.INFO, logger="regime"):
        for i in range(12):                     # 1시간 동안 5분마다
            clk.t = datetime(2026, 12, 23, 16, 0, tzinfo=KST) + timedelta(minutes=5 * i)
            await rf.refresh_display(force=True)
    n = sum("지수 표시값 조회 실패" in r.getMessage() for r in caplog.records)
    assert n <= 4, n                            # 지수 2개 × (처음 + 30분 뒤 한 번) 이하. 고치기 전 24줄


def test_repeat_warn_info_level():
    t = [0.0]
    lg = logging.getLogger("t_repeat_info")
    seen = []
    lg.log = lambda lvl, msg, *a: seen.append((lvl, msg % a if a else msg))
    rw = RepeatWarn(lg, every_s=60, now=lambda: t[0], level=logging.INFO)
    rw.warn("k", "실패 %s", "403")
    t[0] = 10.0
    rw.warn("k", "실패 %s", "403")
    t[0] = 61.0
    rw.warn("k", "실패 %s", "403")
    assert [lvl for lvl, _ in seen] == [logging.INFO, logging.INFO]
    assert "1번 더" in seen[1][1]
