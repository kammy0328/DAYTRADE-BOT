"""시간대: 보통은 zoneinfo(설치본에 tzdata 포함). 시간대 파일을 못 찾아도 프로그램이 켜지도록 직접 만든 대체 시간대를 쓴다.

예전에 업데이트 설치가 꼬여 tzdata 가 빠지자 'No time zone found with key Asia/Seoul' 로 아예 켜지지 않은 적이 있다.
- Asia/Seoul: UTC+9, 서머타임 없음 → 고정 오프셋과 같다.
- America/New_York: 미국 동부 규칙 (3월 둘째 일요일 02:00 ~ 11월 첫째 일요일 02:00 서머타임, 2007년 이후 규칙).
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone, tzinfo

log = logging.getLogger("tz")

_H = timedelta(hours=1)


def _nth_sunday(year: int, month: int, n: int) -> datetime:
    d = datetime(year, month, 1)
    d += timedelta(days=(6 - d.weekday()) % 7)        # 첫째 일요일
    return d + timedelta(weeks=n - 1)


class USEastern(tzinfo):
    """zoneinfo 가 없을 때 쓰는 미국 동부 시간 (EST -5 / EDT -4)."""

    key = "America/New_York"

    @staticmethod
    def _range(year: int) -> tuple[datetime, datetime]:
        """서머타임 시작(현지 02:00)과 끝(서머타임 기준 현지 02:00), 현지 시각."""
        return _nth_sunday(year, 3, 2) + 2 * _H, _nth_sunday(year, 11, 1) + 2 * _H

    def dst(self, dt):
        if dt is None:
            return timedelta(0)
        start, end = self._range(dt.year)
        t = dt.replace(tzinfo=None)
        if start <= t < end - _H:
            return _H
        if end - _H <= t < end:                 # 11월에 두 번 오는 01시대: fold=0 이 서머타임
            return timedelta(0) if getattr(dt, "fold", 0) else _H
        return timedelta(0)

    def utcoffset(self, dt):
        return timedelta(hours=-5) + self.dst(dt)

    def tzname(self, dt):
        return "EDT" if self.dst(dt) else "EST"

    def fromutc(self, dt):
        start, end = self._range(dt.year)
        u = dt.replace(tzinfo=None)
        if start + 5 * _H <= u < end + 4 * _H:   # UTC 로 본 서머타임 구간
            return (u - 4 * _H).replace(tzinfo=self)
        loc = u - 5 * _H
        fold = 1 if end - _H <= loc < end else 0
        return loc.replace(tzinfo=self, fold=fold)

    def __repr__(self) -> str:
        return "USEastern()"


_FALLBACK = {"Asia/Seoul": lambda: timezone(timedelta(hours=9), "KST"), "America/New_York": USEastern}


def get_tz(name: str) -> tzinfo:
    try:
        from zoneinfo import ZoneInfo
        return ZoneInfo(name)
    except Exception as e:  # noqa: BLE001 — ZoneInfoNotFoundError, 모듈 없음 등
        if name in _FALLBACK:
            log.warning("시간대 파일(%s)을 찾지 못해 내장 규칙으로 대신합니다: %r", name, e)
            return _FALLBACK[name]()
        raise
