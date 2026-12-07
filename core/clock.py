"""KST 시계 + 장 운영 단계.

demo/backtest 에서는 SimClock 으로 시간을 배속하거나 수동으로 진행한다.
"""
from __future__ import annotations

import enum
import time as _time
from datetime import date, datetime, time, timedelta, timezone

KST = timezone(timedelta(hours=9))


def kst_now() -> datetime:
    return datetime.now(KST)


class Clock:
    def now(self) -> datetime:
        return kst_now()

    def monotonic(self) -> float:
        return _time.monotonic()

    @property
    def speed(self) -> float:
        return 1.0


class SimClock(Clock):
    """시작 시각부터 speed 배속으로 흐르는 시계. manual=True면 advance()로만 진행."""

    def __init__(self, start: datetime, speed: float = 1.0, manual: bool = False):
        self._start = start
        self._speed = speed
        self._manual = manual
        self._t0 = _time.monotonic()
        self._offset = timedelta(0)

    def now(self) -> datetime:
        if self._manual:
            return self._start + self._offset
        return self._start + timedelta(seconds=(_time.monotonic() - self._t0) * self._speed)

    def monotonic(self) -> float:
        if self._manual:
            return self._offset.total_seconds()
        return (_time.monotonic() - self._t0) * self._speed

    def advance(self, seconds: float) -> None:
        self._offset += timedelta(seconds=seconds)

    def set(self, dt: datetime) -> None:
        self._start = dt
        self._offset = timedelta(0)
        self._t0 = _time.monotonic()

    @property
    def speed(self) -> float:
        return self._speed


class Phase(str, enum.Enum):
    CLOSED = "CLOSED"            # 장외
    PREOPEN = "PREOPEN"          # 08:40 ~ 09:00 준비
    OPENING = "OPENING"          # 09:00 ~ 09:05 진입 금지 구간
    TRADING = "TRADING"          # 신규 진입 가능
    NO_NEW_ENTRY = "NO_NEW_ENTRY"  # 진입 마감 ~ 청산 시작
    LIQUIDATION = "LIQUIDATION"  # 15:15 ~ 15:20 청산
    CLOSING_AUCTION = "CLOSING_AUCTION"  # 15:20 ~ 15:30 종가 단일가
    AFTER = "AFTER"              # 장 마감 후

    @property
    def label(self) -> str:
        return {
            "CLOSED": "장 시작 전", "PREOPEN": "장 시작 준비", "OPENING": "장 초반 관망",
            "TRADING": "매매 중", "NO_NEW_ENTRY": "신규 진입 마감", "LIQUIDATION": "장 마감 청산",
            "CLOSING_AUCTION": "종가 단일가", "AFTER": "장 마감",
        }[self.value]


class MarketSchedule:
    def __init__(self, settings, holiday: bool = False):
        self.s = settings
        self.holiday = holiday
        # 토스 장 운영 캘린더로 덮어쓸 수 있는 값
        self.open_t: time = settings.t("market_open")
        self.auction_t: time = settings.t("closing_auction")
        self.close_t: time = settings.t("market_close")

    def apply_calendar(self, regular: dict | None) -> None:
        """market-calendar/KR 의 today.integrated.regularMarket 를 반영 (조기 개장/지연 대응)."""
        if not regular:
            self.holiday = True
            return
        self.holiday = False
        try:
            self.open_t = datetime.fromisoformat(regular["startTime"]).timetz().replace(tzinfo=None)
            self.auction_t = datetime.fromisoformat(regular["singlePriceAuctionStartTime"]).timetz().replace(tzinfo=None)
            self.close_t = datetime.fromisoformat(regular["endTime"]).timetz().replace(tzinfo=None)
        except (KeyError, ValueError, TypeError):
            pass

    def _shift(self, base: time) -> time:
        """설정 시각은 09:00 개장 기준. 개장 시각이 바뀌면 같은 만큼 민다."""
        delta = (datetime.combine(date.today(), self.open_t) - datetime.combine(date.today(), time(9, 0)))
        return (datetime.combine(date.today(), base) + delta).time()

    def phase(self, now: datetime) -> Phase:
        if self.holiday or now.weekday() >= 5:
            return Phase.CLOSED
        t = now.time().replace(tzinfo=None)
        s = self.s
        if t < self._shift(s.t("preopen")):
            return Phase.CLOSED
        if t < self.open_t:
            return Phase.PREOPEN
        if t < self._shift(s.t("no_entry_until")):
            return Phase.OPENING
        if t < self._shift(s.t("entry_cutoff")):
            return Phase.TRADING
        if t < self._shift(s.t("liquidation_start")):
            return Phase.NO_NEW_ENTRY
        if t < self.auction_t:
            return Phase.LIQUIDATION
        if t < self.close_t:
            return Phase.CLOSING_AUCTION
        return Phase.AFTER

    def is_peak(self, now: datetime) -> bool:
        t = now.time().replace(tzinfo=None)
        return time(9, 0) <= t < time(9, 10)

    def at(self, now: datetime, key: str) -> datetime:
        return datetime.combine(now.date(), self._shift(self.s.t(key)), tzinfo=KST)
