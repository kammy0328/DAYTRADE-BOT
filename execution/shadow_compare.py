"""가상 매매(페이퍼·후보 페이퍼) vs 같은 날 리플레이 (12-29).

실거래 잠금 중에는 '실제 vs 리플레이' 비교가 돌지 않아(실거래가 0건), 전략을 고르는 리플레이와 실거래 전환을 정하는 가상 매매가
서로 맞는지 아무도 보지 않았다. 12-29 에 손으로 맞춰 보니 3번 모두 가상 쪽이 0.2~0.8%p 좋았고, 까닭은 둘이었다:
가상 체결이 실제보다 후함(broker/paper_broker.py 체결 모델 2), 정규장 전 거래량이 오늘 쪽에만 들어감(market_data/candle_builder.py).
→ 매일 장 마감 뒤 자동 판단이 그날 칸을 채우면 둘을 비교해 shadow_compare_<시장>.json 에 남긴다.

그날 하루를 온전히 돈 날만 센다: 엔진이 매매 시간 시작에 있었고(늦게 켜지지 않음) 장 마감까지 갔을 때 (kv 'sessions').
"""
from __future__ import annotations

import json
import logging

import config.settings as _cs
from broker.paper_broker import FILL_MODEL

log = logging.getLogger("compare")

KEEP = 160                 # 남겨 둘 줄 수
RECENT = 20                # 요약에 쓰는 최근 거래일
MIN_DAYS = 5               # 이만큼은 쌓여야 판정
GAP_DAY = 0.001            # 하루 평균 0.1%p 넘게
GAP_SHARE = 0.7            # 그리고 70% 넘는 날이 같은 쪽이면 '후함/박함'
NAMES = {"paper": "페이퍼", "cand": "후보"}


def path_for(market: str):
    return _cs.DATA_DIR / f"shadow_compare_{market.lower()}.json"


def load(market: str) -> list[dict]:
    """지금 체결 모델로 비교한 줄만 (모델이 바뀌면 예전 비교는 쓰지 않는다)."""
    try:
        b = json.loads(path_for(market).read_text(encoding="utf-8"))
        return list(b.get("rows") or []) if b.get("v") == FILL_MODEL else []
    except (OSError, ValueError, AttributeError):
        return []


def _save(market: str, rows: list[dict]) -> None:
    p = path_for(market)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps({"v": FILL_MODEL, "rows": rows[-KEEP:]}, ensure_ascii=False), encoding="utf-8")
    tmp.replace(p)


def note_session(db, day: str, pick: str, capital: float, late: bool = False, end: bool = False) -> None:
    """엔진이 매매 시간 시작·장 마감에 부른다: 그날 어떤 전략으로, 온전히 돌았나."""
    s = db.kv_get("sessions", {}) or {}
    if not end:
        if day not in s:                            # 장중에 껐다 켜도 처음 적은 것을 지킨다
            s[day] = {"pick": pick, "late": bool(late), "end": False, "cap": capital, "v": FILL_MODEL}
    elif day in s:
        s[day]["end"], s[day]["cap"] = True, capital
    else:
        return                                      # 매매 시간에 없었던 날
    db.kv_set("sessions", {d: s[d] for d in sorted(s)[-12:]})


def update(market: str, engines: dict, body: dict) -> list[dict]:
    """engines: {'paper': 엔진, 'cand': 엔진}. body: 자동 판단 표(wf_matrix). 새로 비교한 줄을 돌려준다."""
    rows = load(market)
    have = {(r["day"], r["who"]) for r in rows}
    mat, det = body.get("matrix") or {}, body.get("detail") or {}
    new = []
    for who, e in engines.items():
        if e is None:
            continue
        for day, s in sorted((e.db.kv_get("sessions", {}) or {}).items()):
            if (day, who) in have or not s.get("end") or s.get("late") or s.get("v") != FILL_MODEL:
                continue
            rep = (mat.get(s.get("pick")) or {}).get(day)
            cap = float(s.get("cap") or 0)
            if rep is None or cap <= 0:
                continue
            tr = e.db.trades_for_day(day)
            dd = (det.get(s["pick"]) or {}).get(day) or {}
            row = {"day": day, "who": who, "pick": s["pick"], "act": round(sum(float(t.get("net") or 0) for t in tr) / cap, 6),
                   "n": len(tr), "rep": round(float(rep), 6), "rn": dd.get("trades")}
            if dd.get("syms"):      # 01-02: 리플레이가 산 종목·시각. 가상 0회 · 리플레이 6회 같은 날 어디서 갈렸는지 보려고
                row["rs"] = list(dd["syms"])
            new.append(row)
    if new:
        _save(market, sorted(rows + new, key=lambda r: (r["day"], r["who"])))
    return new


def summary(rows: list[dict], who: str = "paper", recent: int = RECENT) -> dict:
    r = sorted((x for x in rows if x["who"] == who), key=lambda x: x["day"])[-recent:]
    n = len(r)
    act, rep = sum(x["act"] for x in r), sum(x["rep"] for x in r)
    up = sum(1 for x in r if x["act"] > x["rep"] + 1e-9)
    down = sum(1 for x in r if x["act"] < x["rep"] - 1e-9)
    verdict = "기록 부족"
    if n >= MIN_DAYS:
        g = (act - rep) / n
        verdict = ("가상이 리플레이보다 꾸준히 후함" if g >= GAP_DAY and up / n >= GAP_SHARE else
                   "가상이 리플레이보다 꾸준히 박함" if g <= -GAP_DAY and down / n >= GAP_SHARE else "비슷함")
    return {"n": n, "act": act, "rep": rep, "gap": act - rep, "up": up, "verdict": verdict}


def line(r: dict, s: dict) -> str:
    return (f"{NAMES.get(r['who'], r['who'])} vs 리플레이: {r['day']} 가상 {r['act'] * 100:+.2f}% ({r['n']}회) · 같은 날 리플레이 "
            f"{r['rep'] * 100:+.2f}% ({r['rn'] if r['rn'] is not None else '?'}회) · 최근 {s['n']}일 합계 {s['act'] * 100:+.2f}% vs "
            f"{s['rep'] * 100:+.2f}% · {s['verdict']}"
            + (f" · 리플레이 매수 {', '.join(r['rs'])}" if r.get("rs") else ""))
