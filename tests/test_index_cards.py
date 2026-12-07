"""지수 카드: 날이 바뀌면 전일 종가를 다시 받고, 장 밖에는 마지막 거래일 종가·등락을 보여준다."""
from datetime import datetime, timedelta
from types import SimpleNamespace
from zoneinfo import ZoneInfo

from config.settings import RegimeSettings
from market_data.regime_filter import RegimeFilter

KST = ZoneInfo("Asia/Seoul")


class Clock:
    def __init__(self, t):
        self.t = t

    def now(self):
        return self.t


class FakeIndexMD:
    """KOSPI 하나만 있는 가짜 시세. prev_close 는 날짜별로 다르게 돌려준다."""

    def __init__(self, clock):
        self.clock = clock
        self.calls = 0

    async def get_index_prices(self, syms):
        return {"KOSPI": 2600.0}

    async def get_index_prev_close(self, sym):
        self.calls += 1
        return {8: 2500.0, 9: 2580.0}[self.clock.now().day]

    async def get_index_candles_1m(self, sym, count=200):
        t0 = self.clock.now().replace(hour=9, minute=0, second=0, microsecond=0)
        return [{"t": t0 + timedelta(minutes=i), "c": 2590.0 + i} for i in range(3)]

    async def get_index_daily(self, sym, count=3):
        d = datetime(2026, 12, 4, tzinfo=KST)
        return [{"t": d, "c": 2550.0}, {"t": d + timedelta(days=1), "c": 2601.0}]


def _rf(clock, md):
    s = SimpleNamespace(regime=RegimeSettings(indices=["KOSPI"]), market="KR")
    return RegimeFilter(s, md, None, clock)


async def test_prev_close_refetched_when_day_changes():
    clock = Clock(datetime(2026, 12, 8, 10, 0, tzinfo=KST))
    md = FakeIndexMD(clock)
    rf = _rf(clock, md)
    await rf.update()
    st = rf.indices["KOSPI"]
    assert st.prev_close == 2500.0 and abs(st.change - 0.04) < 1e-9
    await rf.update()
    assert md.calls == 1                       # 같은 날은 다시 받지 않음
    clock.t = datetime(2026, 12, 9, 10, 0, tzinfo=KST)
    await rf.update()
    assert md.calls == 2 and st.prev_close == 2580.0   # 다음 날: 새 전일 종가 (예전엔 어제 값을 계속 씀)
    card = rf.to_dict()["cards"][0]
    assert card["live"] and card["name"] == "코스피" and card["prev"] == 2580.0
    assert len(card["spark"]) == 4             # 오늘 1분봉 3개 + 현재가


async def test_display_values_outside_session():
    clock = Clock(datetime(2026, 12, 6, 12, 0, tzinfo=KST))   # 토요일: 오늘 분봉 없음
    md = FakeIndexMD(clock)

    async def no_today(sym, count=200):
        return []
    md.get_index_candles_1m = no_today
    rf = _rf(clock, md)
    assert rf.need_display
    await rf.refresh_display()
    card = rf.to_dict()["cards"][0]
    assert not card["live"]
    assert card["price"] == 2601.0 and card["prev"] == 2550.0
    assert abs(card["chg"] - (2601.0 / 2550.0 - 1)) < 1e-12
    assert card["day"] == "2026-12-05"
    # 5분 안에는 다시 조회하지 않음
    md.get_index_daily = None
    await rf.refresh_display()
