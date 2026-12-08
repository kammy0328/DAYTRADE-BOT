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
    """실시간 시계. tz 를 주면 그 시장 현지 시각으로 now() 를 돌려준다."""

    def __init__(self, tz=None):
        self.tz = tz or KST

    def now(self) -> datetime:
        return datetime.now(self.tz)

    def monotonic(self) -> float:
        return _time.monotonic()

    @property
    def speed(self) -> float:
        return 1.0


class SimClock(Clock):
    """시작 시각부터 speed 배속으로 흐르는 시계. manual=True면 advance()로만 진행."""

    def __init__(self, start: datetime, speed: float = 1.0, manual: bool = False):
        self.tz = start.tzinfo or KST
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
    """시장 현지 시각 기준 장 단계. now 는 어떤 시간대로 와도 현지 시각으로 바꿔 판단한다."""

    def __init__(self, settings, holiday: bool = False):
        self.s = settings
        self.holiday = holiday
        prof = getattr(settings, "profile", None)
        self.tz = prof.tz if prof else KST
        h, m = (prof.open_hm if prof else "09:00").split(":")
        self.base_open = time(int(h), int(m))
        # 토스 장 운영 캘린더로 덮어쓸 수 있는 값
        self.open_t: time = settings.t("market_open")
        self.auction_t: time = settings.t("closing_auction")
        self.close_t: time = settings.t("market_close")
        self.base_close: time = self.close_t
        self.calendar_note = ""

    def apply_calendar(self, regular: dict | None) -> None:
        """토스 장 운영 캘린더의 정규장(regularMarket, KST 표기)을 현지 시각으로 반영 (조기 개장·조기 폐장 대응)."""
        if not regular:
            self.holiday = True
            return
        self.holiday = False

        def local(key):
            dt = datetime.fromisoformat(regular[key])
            if dt.tzinfo is None:            # 토스 캘린더는 KST 표기. 시간대가 빠져 있으면 KST 로 본다 (PC 시간대와 무관)
                dt = dt.replace(tzinfo=KST)
            return dt.astimezone(self.tz).time().replace(tzinfo=None)
        try:
            o, c = local("startTime"), local("endTime")
            a = local("singlePriceAuctionStartTime") if regular.get("singlePriceAuctionStartTime") else c
        except (KeyError, ValueError, TypeError):
            return
        # 안전장치: 개장 시각이 기본값과 2시간 넘게 다르면 잘못 읽은 것으로 보고 기본 시간표 유지
        shift = abs((datetime.combine(date.today(), o) - datetime.combine(date.today(), self.base_open)).total_seconds())
        if shift > 2 * 3600:
            self.calendar_note = f"장 운영 정보의 개장 시각({o})이 이상해 기본 시간표를 씁니다"
            return
        self.open_t, self.close_t, self.auction_t = o, c, a

    def _end(self, base: time) -> time:
        """장 끝 쪽 시각(진입 마감·청산 시작): 개장 기준으로 민 시각과, 폐장 기준(폐장 몇 분 전)으로 당긴 시각 중 이른 쪽.
        조기 폐장(예: 미국 12/24 13:00)에도 마감 전에 청산하도록. 예전엔 개장 기준으로만 밀어서 장이 닫힌 뒤에도 '매매 중'이었다."""
        by_open = self._shift(base)
        before_close = datetime.combine(date.today(), self.base_close) - datetime.combine(date.today(), base)
        by_close = (datetime.combine(date.today(), self.close_t) - before_close).time()
        return min(by_open, by_close)

    def _shift(self, base: time) -> time:
        """설정 시각은 기본 개장 시각 기준. 개장 시각이 바뀌면 같은 만큼 민다."""
        delta = (datetime.combine(date.today(), self.open_t) - datetime.combine(date.today(), self.base_open))
        return (datetime.combine(date.today(), base) + delta).time()

    def phase(self, now: datetime) -> Phase:
        now = now.astimezone(self.tz)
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
        if t < self._end(s.t("entry_cutoff")):
            return Phase.TRADING
        if t < self._end(s.t("liquidation_start")):
            return Phase.NO_NEW_ENTRY
        if t < self.auction_t:
            return Phase.LIQUIDATION
        if t < self.close_t:
            return Phase.CLOSING_AUCTION
        return Phase.AFTER

    def is_peak(self, now: datetime) -> bool:
        """토스 ORDER_INFO 피크 한도(09:00~09:10 KST) 구간 여부."""
        t = now.astimezone(KST).time().replace(tzinfo=None)
        return time(9, 0) <= t < time(9, 10)

    def next_open(self, now: datetime) -> datetime:
        """다음 정규장 개장 시각 (오늘 장 전이면 오늘, 아니면 다음 평일. 공휴일은 그날 캘린더를 받아야 알 수 있음)."""
        loc = now.astimezone(self.tz)
        if not self.holiday and loc.weekday() < 5 and loc.time().replace(tzinfo=None) < self.open_t:
            return datetime.combine(loc.date(), self.open_t, tzinfo=self.tz)
        d = loc.date() + timedelta(days=1)
        while d.weekday() >= 5:
            d += timedelta(days=1)
        return datetime.combine(d, self.base_open, tzinfo=self.tz)

    def at(self, now: datetime, key: str) -> datetime:
        now = now.astimezone(self.tz)
        t = self._end(self.s.t(key)) if key in ("entry_cutoff", "liquidation_start", "liquidation_deadline") else self._shift(self.s.t(key))
        return datetime.combine(now.date(), t, tzinfo=self.tz)
