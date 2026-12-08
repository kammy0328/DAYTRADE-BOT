"""조기 폐장·늦은 개장: 진입 마감과 청산이 폐장보다 먼저 오는지."""
from datetime import datetime

from config.settings import Settings
from core.clock import Phase, MarketSchedule
from core.market import MARKETS


def sched(market):
    s = Settings()
    s.market = market
    s.apply_market_defaults()
    return MarketSchedule(s)


def test_us_early_close_moves_cutoff_and_liquidation():
    sc = sched("US")
    tz = MARKETS["US"].tz
    # 12/24 정규장 09:30~13:00 (토스 캘린더는 KST 로 준다: 23:30 ~ 03:00)
    sc.apply_calendar({"startTime": "2026-12-24T23:30:00+09:00", "endTime": "2026-12-25T03:00:00+09:00"})
    at = lambda h, m: datetime(2026, 12, 24, h, m, tzinfo=tz)  # noqa: E731
    assert sc.phase(at(12, 30)) == Phase.TRADING
    assert sc.phase(at(12, 42)) == Phase.NO_NEW_ENTRY          # 폐장 20분 전 진입 마감 (평소 15:40)
    assert sc.phase(at(12, 50)) in (Phase.LIQUIDATION, Phase.CLOSING_AUCTION)   # 청산 시작 (평소 15:45)
    assert sc.phase(at(13, 30)) == Phase.AFTER                 # 예전엔 여기서 '매매 중'
    assert sc.at(at(9, 0), "liquidation_start").time().hour == 12


def test_normal_day_unchanged_and_late_open_still_shifts():
    us, kr = sched("US"), sched("KR")
    assert us.phase(datetime(2026, 12, 8, 15, 41, tzinfo=MARKETS["US"].tz)) == Phase.NO_NEW_ENTRY
    # 국내 수능일: 10:00~16:30 → 진입 마감 16:10, 청산 16:15
    kr.apply_calendar({"startTime": "2026-11-12T10:00:00+09:00", "endTime": "2026-11-12T16:30:00+09:00",
                       "singlePriceAuctionStartTime": "2026-11-12T16:20:00+09:00"})
    tz = MARKETS["KR"].tz
    assert kr.phase(datetime(2026, 11, 12, 16, 5, tzinfo=tz)) == Phase.TRADING
    assert kr.phase(datetime(2026, 11, 12, 16, 12, tzinfo=tz)) == Phase.NO_NEW_ENTRY
