"""경제 일정: 변동이 큰 날은 매수 수량을 줄이거나 발표 전에 정리한다 (실거래·페이퍼·리플레이 모두 같게).

미국 (뉴욕 날짜)
- CPI·고용보고서(08:30 ET, 개장 전 발표): 하루 동안 매수 수량 절반
- FOMC 결정일(14:00 ET 발표, 14:30 기자회견): 수량 절반 + 13:30 부터 신규 매수 없음 + 13:50 보유 정리
- 옵션 만기(셋째 금요일, 3·6·9·12월은 쿼드러플 위칭): 알림만
국내 (서울 날짜)
- 금통위 기준금리 결정일(오전 발표): 하루 동안 매수 수량 절반
- 선물·옵션 동시만기(3·6·9·12월 둘째 목요일): 매수 수량 절반, 그 밖의 달 옵션 만기는 알림만

이 규칙은 검증 전 안전 규칙이다. 자동 판단 표에 '경제 일정 규칙 끔' 후보를 같이 돌려 같은 날들에서 규칙이
도움이 되는지 리플레이로 비교한다 (event_check). 설정 risk.event_rules=False 면 일정은 보여 주되 규칙은 끈다.

일정 출처: 연준 FOMC 일정(2027 개정판: 10월 회의는 정책 결정 없음), 미 노동통계국(BLS) 발표 일정, 한국은행 금통위
2027 정기회의 일정. 한 달에 한 번 연준·BLS 일정을 다시 받아 data/econ_calendar.json 에 더한다 (refresh).
"""
from __future__ import annotations

import json
import logging
import re
import time as _time
from datetime import date, time, timedelta
from pathlib import Path

log = logging.getLogger("econ")

FOMC = {  # 정책 결정 발표일 (회의 둘째 날)
    "2026-01-28", "2026-03-18", "2026-04-29", "2026-06-17", "2026-07-29", "2026-09-16", "2026-10-28", "2026-12-09",
    "2027-01-27", "2027-03-17", "2027-04-28", "2027-06-09", "2027-07-28", "2027-09-15", "2027-11-17",
    "2028-01-26",
}
FOMC_NO_DECISION = {"2027-10-27"}           # 전략 논의만 하는 회의 (자동 갱신으로 들어와도 뺀다)
CPI = {
    "2026-01-13", "2026-02-13", "2026-03-11", "2026-04-10", "2026-10-14", "2026-11-10", "2026-12-10",
    "2027-01-13", "2027-02-11", "2027-03-10", "2027-04-13", "2027-05-12", "2027-06-10", "2027-07-14",
    "2027-08-11", "2027-09-14", "2027-10-14", "2027-11-10", "2027-12-10",
}
NFP = {
    "2026-01-09", "2026-02-11", "2026-03-06", "2026-04-03", "2026-05-08", "2026-09-04", "2026-10-02", "2026-11-06",
    "2026-12-04",
    "2027-01-08", "2027-02-05", "2027-03-05", "2027-04-02", "2027-05-07", "2027-06-04", "2027-07-02",
    "2027-08-06", "2027-09-03", "2027-10-08", "2027-11-05", "2027-12-03",
}
BOK = {  # 한국은행 통화정책방향 결정회의 (기준금리 결정)
    "2026-11-26",
    "2027-01-14", "2027-02-25", "2027-04-09", "2027-05-27", "2027-07-15", "2027-08-26", "2027-10-15", "2027-11-25",
}
BUILTIN_UNTIL = {"US": date(2027, 12, 31), "KR": date(2027, 11, 30)}

SIZE_FACTOR = 0.5
FOMC_NO_ENTRY = time(13, 30)
FOMC_FLATTEN = time(13, 50)

_extra: dict | None = None
_extra_at = 0.0


def _data_path() -> Path:
    from config.settings import DATA_DIR
    return DATA_DIR / "econ_calendar.json"


def _fetched() -> dict:
    """자동으로 받아 둔 일정 (1분 캐시)."""
    global _extra, _extra_at
    if _extra is None or _time.monotonic() - _extra_at > 60:
        try:
            _extra = json.loads(_data_path().read_text(encoding="utf-8"))
        except (OSError, ValueError):
            _extra = {}
        _extra_at = _time.monotonic()
    return _extra or {}


def _sets() -> dict[str, set]:
    f = _fetched()
    return {"fomc": (FOMC | set(f.get("fomc", []))) - FOMC_NO_DECISION, "cpi": CPI | set(f.get("cpi", [])),
            "nfp": NFP | set(f.get("nfp", [])), "bok": BOK}


def covered_until(market: str) -> date:
    base = BUILTIN_UNTIL.get(market, BUILTIN_UNTIL["US"])
    if market != "US":
        return base
    f = _fetched()
    days = [d for k in ("fomc", "cpi", "nfp") for d in f.get(k, [])]
    try:
        return max([base] + [date.fromisoformat(d) for d in days])
    except ValueError:
        return base


def _nth_weekday(y: int, m: int, weekday: int, n: int) -> date:
    d = date(y, m, 1)
    d += timedelta(days=(weekday - d.weekday()) % 7)
    return d + timedelta(weeks=n - 1)


def events(day: date, market: str = "US") -> dict:
    """그날(그 시장 현지 날짜) 일정과 적용할 규칙."""
    k = day.isoformat()
    s = _sets()
    names: list[str] = []
    big = False
    no_entry = flatten = anchor = None      # anchor: 변동이 몰리는 시각 (현지) — '발표 직후만' 규칙의 기준
    if market == "US":
        if k in s["fomc"]:
            names.append("FOMC 금리 결정 (14:00 ET)")
            big, no_entry, flatten = True, FOMC_NO_ENTRY, FOMC_FLATTEN
        if k in s["cpi"]:
            names.append("소비자물가(CPI) 발표 (08:30 ET)")
            big, anchor = True, time(9, 30)               # 개장 전 발표 → 개장 직후에 반영
        if k in s["nfp"]:
            names.append("고용보고서 발표 (08:30 ET)")
            big, anchor = True, time(9, 30)
        if day == _nth_weekday(day.year, day.month, 4, 3):
            names.append("쿼드러플 위칭 (분기 옵션·선물 만기)" if day.month in (3, 6, 9, 12) else "월간 옵션 만기")
    else:
        if k in s["bok"]:
            names.append("금통위 기준금리 결정 (오전)")
            big, anchor = True, time(10, 0)               # 결정 발표 무렵
        if day == _nth_weekday(day.year, day.month, 3, 2):
            if day.month in (3, 6, 9, 12):
                names.append("선물·옵션 동시만기")
                big, anchor = True, anchor or time(9, 0)
            else:
                names.append("옵션 만기")
    if big and anchor is None and flatten is not None:
        anchor = time(9, 30)
    return {"day": k, "market": market, "names": names, "size_factor": SIZE_FACTOR if big else 1.0,
            "no_entry_after": no_entry, "flatten_at": flatten, "anchor": anchor, "stale": day > covered_until(market)}


MODES = {"day_half": "하루 종일 수량 절반", "open_skip": "발표 직후 30분 신규 매수 쉼", "open_half": "발표 직후 60분 수량 절반",
         "off": "규칙 끔"}


def rules_for(ev: dict, mode: str, tz) -> list[dict]:
    """그날 일정 + 규칙 방식 → 리스크 관리자가 쓰는 시간 창 목록. FOMC 발표 전 중단은 끔이 아니면 항상."""
    from datetime import datetime as _dt
    if mode == "off" or ev["size_factor"] >= 1.0:
        return []
    reason = " · ".join(n for n in ev["names"] if "만기" not in n or "동시" in n)
    out = []
    a = ev.get("anchor")

    def plus(t, mins):
        return (_dt.combine(date(2000, 1, 1), t) + timedelta(minutes=mins)).time()
    if mode == "open_skip" and a:
        out.append({"kind": "block", "tz": tz, "start": a, "end": plus(a, 30), "reason": f"{reason}: 발표 직후 30분 신규 매수 쉼"})
    elif mode == "open_half" and a:
        out.append({"kind": "half", "tz": tz, "start": a, "end": plus(a, 60), "reason": reason})
    elif mode == "day_half" or not a:
        out.append({"kind": "half", "tz": tz, "start": None, "end": None, "reason": reason})
    if ev.get("no_entry_after"):
        out.append({"kind": "block", "tz": tz, "start": ev["no_entry_after"], "end": None,
                    "reason": f"FOMC 발표 전 신규 매수 중단 ({ev['no_entry_after'].strftime('%H:%M')} ET 부터)"})
    return out


def upcoming(day: date, n_days: int = 7, market: str = "US") -> list[dict]:
    out = []
    for i in range(n_days):
        d = day + timedelta(days=i)
        if d.weekday() < 5:
            e = events(d, market)
            if e["names"]:
                out.append(e)
    return out


# ---------------------------------------------------------------------- 자동 갱신 (한 달에 한 번)
FED_URL = "https://www.federalreserve.gov/monetarypolicy/fomccalendars.htm"
BLS_ICS = "https://www.bls.gov/schedule/news_release/bls.ics"
REFRESH_DAYS = 30
_MONTHS = {m: i + 1 for i, m in enumerate(["January", "February", "March", "April", "May", "June", "July", "August",
                                            "September", "October", "November", "December"])}
_SHORT = {m[:3]: v for m, v in _MONTHS.items()}


def parse_fed(html: str) -> list[str]:
    """연준 FOMC 일정 페이지 → 결정일(회의 둘째 날) 목록. 정책 결정이 없는 전략 회의·임시 회의는 뺀다."""
    text = re.sub(r"<[^>]+>", "\n", html)
    text = re.sub(r"[ \t\r]+", " ", text)
    out = []
    for sec in re.split(r"(?=\b\d{4} FOMC Meetings\b)", text):
        ym = re.match(r"(\d{4}) FOMC Meetings", sec)
        if not ym:
            continue
        year = int(ym.group(1))
        pat = re.compile(r"\b(January|February|March|April|May|June|July|August|September|October|November|December|"
                         r"(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)/(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec))"
                         r"\s*\n\s*(\d{1,2})-(\d{1,2})\*?")
        ms = list(pat.finditer(sec))
        for i, t in enumerate(ms):
            mon, d2 = t.group(1), int(t.group(3))
            tail = sec[t.end(): ms[i + 1].start() if i + 1 < len(ms) else t.end() + 400][:400]
            if re.search(r"Strategy Meeting|unscheduled|notation vote", tail, re.I):
                continue
            m = _MONTHS.get(mon) or _SHORT.get(mon.split("/")[-1])
            if not m:
                continue
            try:
                out.append(date(year, m, d2).isoformat())
            except ValueError:
                continue
    return sorted(set(out))


def parse_bls_ics(ics: str) -> dict[str, list[str]]:
    """BLS 발표 일정(ICS) → CPI·고용보고서 발표일."""
    out = {"cpi": set(), "nfp": set()}
    for ev in re.findall(r"BEGIN:VEVENT(.*?)END:VEVENT", ics, re.S):
        ev = re.sub(r"\r?\n[ \t]", "", ev)                    # ICS 줄 이어쓰기
        sm = re.search(r"^SUMMARY[^:]*:(.*)$", ev, re.M)
        dt = re.search(r"^DTSTART[^:]*:(\d{8})", ev, re.M)
        if not sm or not dt:
            continue
        s = sm.group(1)
        d = f"{dt.group(1)[:4]}-{dt.group(1)[4:6]}-{dt.group(1)[6:8]}"
        if s.startswith("Consumer Price Index"):
            out["cpi"].add(d)
        elif s.startswith("Employment Situation") and "Veterans" not in s:
            out["nfp"].add(d)
    return {k: sorted(v) for k, v in out.items()}


async def refresh(force: bool = False) -> dict:
    """연준·BLS 일정을 다시 받아 저장 (한 달에 한 번). 실패하면 예전 값을 그대로 쓴다."""
    import aiohttp
    f = dict(_fetched())
    if not force and _time.time() - float(f.get("at") or 0) < REFRESH_DAYS * 86400:
        return {"ok": True, "skipped": True}
    hdr = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126 Safari/537.36",
           "Accept-Language": "en-US,en;q=0.9"}
    got, errs = {}, []
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=30), headers=hdr, trust_env=True) as s:
        for key, url in (("fed", FED_URL), ("bls", BLS_ICS)):
            try:
                async with s.get(url) as r:
                    if r.status != 200:
                        raise RuntimeError(f"HTTP {r.status}")
                    got[key] = await r.text()
            except Exception as e:  # noqa: BLE001
                errs.append(f"{key}: {e!r}"[:120])
    if "fed" in got:
        fomc = parse_fed(got["fed"])
        if len(fomc) >= 6:                                 # 이상하게 적게 읽히면 버린다
            f["fomc"] = sorted(set(f.get("fomc", [])) | set(fomc))
    if "bls" in got:
        b = parse_bls_ics(got["bls"])
        for k in ("cpi", "nfp"):
            if len(b[k]) >= 6:
                f[k] = sorted(set(f.get(k, [])) | set(b[k]))
    f["at"] = _time.time() if got else float(f.get("at") or 0)
    f["errors"] = errs
    try:
        _data_path().write_text(json.dumps(f, ensure_ascii=False), encoding="utf-8")
    except OSError as e:
        errs.append(repr(e))
    global _extra
    _extra = None
    if errs:
        log.warning("경제 일정 갱신 일부 실패: %s", "; ".join(errs))
    return {"ok": bool(got), "errors": errs, "fomc": len(f.get("fomc", [])), "cpi": len(f.get("cpi", [])),
            "nfp": len(f.get("nfp", []))}


VARIANTS = {"mom_base": "day_half", "ev_off": "off", "ev_open_skip": "open_skip", "ev_open_half": "open_half"}


def event_check(market: str, matrix: dict) -> dict | None:
    """리플레이 성적표에서 일정 있는 날만 골라 규칙 방식별(하루 절반·발표 직후 쉼·직후 절반·끔) 합계 비교."""
    rows = {mode: matrix.get(k) or {} for k, mode in VARIANTS.items()}
    common = set(rows["day_half"]) & set(rows["off"])
    days = [d for d in sorted(common) if events(date.fromisoformat(d), market)["size_factor"] < 1]
    if not days:
        return None
    sums = {mode: sum(r[d] for d in days) for mode, r in rows.items() if all(d in r for d in days)}
    a, b = sums["day_half"], sums["off"]
    best = max(sums, key=sums.get)
    return {"days": len(days), "on": a, "off": b, "diff": a - b, "modes": {m: {"label": MODES[m], "sum": v} for m, v in sums.items()},
            "best": best, "best_label": MODES[best],
            "verdict": "규칙이 도움" if a - b > 0.001 else "규칙이 손해" if a - b < -0.001 else "차이 거의 없음",
            "list": days[-10:]}
