"""12-23 점검: 허용 IP 차단 중 '지수 조회 실패' 324번, '랭킹 조회 실패' 164번이 14분 동안 로그에 쌓였다.

토큰 발급이 거절되면 1.1.158 부터는 쉬는 동안 같은 오류를 바로 돌려주므로 매 주기마다 같은 경고가 찍힌다.
같은 오류는 처음 한 번 + 10분에 한 번(그동안 몇 번 더 났는지 함께)만 남기고, 성공하면 다시 처음부터 센다.
"""
import logging
from datetime import datetime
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


def test_repeat_warn_first_then_every_interval():
    t = [0.0]
    lg = logging.getLogger("t_repeat")
    seen = []
    lg.warning = lambda msg, *a: seen.append(msg % a if a else msg)
    rw = RepeatWarn(lg, every_s=600, now=lambda: t[0])
    for i in range(100):
        t[0] = i * 3.0                       # 3초마다 300초 동안
        rw.warn("idx", "지수 조회 실패: %s", "403")
    assert len(seen) == 1
    t[0] = 601.0
    rw.warn("idx", "지수 조회 실패: %s", "403")
    assert len(seen) == 2 and "99번 더" in seen[1]
    rw.ok("idx")                             # 성공하면 다시 처음부터
    t[0] = 605.0
    rw.warn("idx", "지수 조회 실패: %s", "403")
    assert len(seen) == 3 and "번 더" not in seen[2]


class FailMD:
    async def get_index_prices(self, syms):
        raise BrokerError(403, "access_denied", "IP address not allowed")


async def test_regime_update_does_not_spam_same_failure(caplog):
    s = SimpleNamespace(regime=RegimeSettings(indices=["KOSPI"]), market="KR")
    rf = RegimeFilter(s, FailMD(), None, Clock(datetime(2026, 12, 23, 4, 40, tzinfo=KST)))
    with caplog.at_level(logging.WARNING, logger="regime"):
        for _ in range(50):
            await rf.update()
    assert sum("지수 조회 실패" in r.getMessage() for r in caplog.records) == 1


async def test_scanner_rank_failure_not_spammed(caplog):
    from market_data.scanner import Scanner

    class MD:
        async def get_rankings(self, kind, count, ex, market="KR"):
            raise BrokerError(403, "access_denied", "IP address not allowed")

    s = SimpleNamespace(scanner=SimpleNamespace(ranking_kinds=["MARKET_TRADING_AMOUNT"]), market="KR")
    sc = Scanner.__new__(Scanner)
    sc.s, sc.sc, sc.md, sc.clock, sc.watch = s, s.scanner, MD(), Clock(datetime(2026, 12, 23, 4, 40, tzinfo=KST)), {}
    with caplog.at_level(logging.WARNING, logger="scanner"):
        for _ in range(30):
            await sc.scan()
    assert sum("랭킹 조회 실패" in r.getMessage() for r in caplog.records) == 1
