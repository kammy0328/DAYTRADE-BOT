"""국내 거래일 어림 계산: 예상·계획 표시에만 쓴다 (12-25).

실제로 오늘 장이 열리는지는 토스 장 운영 캘린더가 정한다 (engine._preopen_tasks). 여기는 '다음 매수는 약 며칠 뒤',
'이번 달 남은 거래일' 같은 앞날 어림에만 쓴다. 12-23 의 이번 달 계획은 평일만 세어 12-25(성탄절)·12-31(연말 휴장)도 사는 날로 봤다.

쉬는 날: 토·일, 관공서 공휴일과 대체공휴일(우주항공청 2027년 월력요항, 2026-06-29 발표), 거래소 연말 휴장(12-31).
표에 없는 해는 날짜가 고정된 공휴일과 연말 휴장만 안다 (설·추석·부처님오신날·대체공휴일·임시공휴일은 모름 → 화면에는 '약'으로 표시).
"""
from __future__ import annotations

import calendar
from datetime import date, timedelta

CLOSED = {
    "2026-12-25", "2026-12-31",
    "2027-01-01", "2027-02-08", "2027-02-09",      # 설 연휴(2/6~2/9, 설날 2/7 일요일 → 2/9 대체공휴일)
    "2027-03-01", "2027-05-03", "2027-05-05", "2027-05-13",      # 삼일절 · 노동절 대체 · 어린이날 · 부처님오신날
    "2027-07-19", "2027-08-16",                    # 제헌절 대체 · 광복절 대체
    "2027-09-14", "2027-09-15", "2027-09-16",      # 추석 연휴
    "2027-10-04", "2027-10-11", "2027-12-27", "2027-12-31",      # 개천절 대체 · 한글날 대체 · 성탄절 대체 · 연말 휴장
}
TABLE_YEARS = {2027}
FIXED = ((1, 1), (3, 1), (5, 1), (5, 5), (6, 6), (7, 17), (8, 15), (10, 3), (10, 9), (12, 25))


def _year_end(year: int) -> date:
    """연말 휴장일: 12-31. 토·일이면 그 앞 평일."""
    d = date(year, 12, 31)
    while d.weekday() >= 5:
        d -= timedelta(days=1)
    return d


def is_trading_day(d: date) -> bool:
    if d.weekday() >= 5 or d.isoformat() in CLOSED:
        return False
    if d.year in TABLE_YEARS:
        return True
    return (d.month, d.day) not in FIXED and d != _year_end(d.year)


def trading_days(start: date, n: int, include_start: bool = False) -> list[date]:
    """start 부터(include_start) 또는 그 다음 날부터 거래일 n 개."""
    out: list[date] = []
    d = start if include_start else start + timedelta(days=1)
    for _ in range(max(0, n) * 3 + 30):
        if len(out) >= n:
            break
        if is_trading_day(d):
            out.append(d)
        d += timedelta(days=1)
    return out


def left_in_month(d: date, include_today: bool) -> int:
    """이번 달에 남은 거래일 수 (오늘 포함 여부는 include_today)."""
    last = calendar.monthrange(d.year, d.month)[1]
    first = d.day if include_today else d.day + 1
    return sum(1 for k in range(first, last + 1) if is_trading_day(date(d.year, d.month, k)))


def first_in_month(d: date) -> date:
    """그 달의 첫 거래일."""
    k = date(d.year, d.month, 1)
    while not is_trading_day(k):
        k += timedelta(days=1)
    return k
