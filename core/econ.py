"""미국 경제 일정: 변동이 큰 날은 매수 수량을 줄이거나 발표 전에 정리한다 (검증 전 안전 규칙, 실거래·페이퍼 모두 같게).

- CPI·고용보고서(08:30 ET, 개장 전 발표): 하루 동안 매수 수량 절반
- FOMC 결정일(14:00 ET 발표, 14:30 기자회견): 매수 수량 절반 + 13:30 부터 신규 매수 없음 + 13:50 에 보유 정리
- 옵션 만기(셋째 금요일, 3·6·9·12월은 쿼드러플 위칭): 브리핑에 알림만

일정 출처: 연준 FOMC 일정(2026-11-12 개정 2027 일정, 10월 회의는 정책 결정 없음), BLS 발표 일정.
표는 2027년 말까지. 그 뒤로는 화면·브리핑에 '일정표 갱신 필요'를 띄운다.
"""
from __future__ import annotations

from datetime import date, time, timedelta

FOMC = {  # 정책 결정 발표일 (회의 둘째 날)
    "2026-12-09",
    "2027-01-27", "2027-03-17", "2027-04-28", "2027-06-09", "2027-07-28", "2027-09-15", "2027-11-17",
    "2028-01-26",
}
CPI = {
    "2026-12-10",
    "2027-01-13", "2027-02-11", "2027-03-10", "2027-04-13", "2027-05-12", "2027-06-10", "2027-07-14",
    "2027-08-11", "2027-09-14", "2027-10-14", "2027-11-10", "2027-12-10",
}
NFP = {
    "2027-01-08", "2027-02-05", "2027-03-05", "2027-04-02", "2027-05-07", "2027-06-04", "2027-07-02",
    "2027-08-06", "2027-09-03", "2027-10-08", "2027-11-05", "2027-12-03",
}
COVERED_UNTIL = date(2027, 12, 31)

SIZE_FACTOR = 0.5
FOMC_NO_ENTRY = time(13, 30)
FOMC_FLATTEN = time(13, 50)


def _third_friday(y: int, m: int) -> date:
    d = date(y, m, 1)
    d += timedelta(days=(4 - d.weekday()) % 7)
    return d + timedelta(weeks=2)


def events(day: date) -> dict:
    """그날(뉴욕 날짜) 일정과 적용할 규칙."""
    k = day.isoformat()
    names = []
    if k in FOMC:
        names.append("FOMC 금리 결정 (14:00 ET)")
    if k in CPI:
        names.append("소비자물가(CPI) 발표 (08:30 ET)")
    if k in NFP:
        names.append("고용보고서 발표 (08:30 ET)")
    opex = day == _third_friday(day.year, day.month)
    if opex:
        names.append("쿼드러플 위칭 (분기 옵션·선물 만기)" if day.month in (3, 6, 9, 12) else "월간 옵션 만기")
    big = k in FOMC or k in CPI or k in NFP
    return {"day": k, "names": names, "size_factor": SIZE_FACTOR if big else 1.0,
            "no_entry_after": FOMC_NO_ENTRY if k in FOMC else None, "flatten_at": FOMC_FLATTEN if k in FOMC else None,
            "stale": day > COVERED_UNTIL}


def upcoming(day: date, n_days: int = 7) -> list[dict]:
    out = []
    for i in range(n_days):
        d = day + timedelta(days=i)
        if d.weekday() < 5:
            e = events(d)
            if e["names"]:
                out.append(e)
    return out
