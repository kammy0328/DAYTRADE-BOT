"""적정 매수가 · 추천 매도가 (12-11 요청: "제일 좋은 방법을 찾아서").

여러 방법으로 가격을 정하고, 과거 일봉으로 "그 방법대로 했다면"을 다시 돌려 고른다.
- 전체 검증: 많은 종목 × 200일 (PC 에서 1주일에 한 번, 장이 닫혔을 때) → 시장별로 가장 나았던 방법
- 종목 검증: 그 종목의 200일로 같은 계산 (표본이 작아 참고용)
추천 가격은 '전체 검증'에서 이긴 방법으로 낸다. 전체 검증이 아직 없으면 종목 검증 1등을 쓰고 그렇다고 적는다.

매수: 오늘 종가 뒤에 지정가를 걸고 W일 안에 닿으면 산다(갭으로 더 낮게 열리면 시가), 산 날부터 H일 뒤 종가에 판다고 보고
      수익을 잰다. 못 사면 수익 0 (현금). '지금 사기'(다음 날 시가)와 신호당 평균 수익으로 비교.
매도: 지금 들고 있다고 보고 W일 안에 지정가에 닿으면 팔고, 못 팔면 W일째 종가에 판다. '지금 팔기'(다음 날 시가),
      'W일 들고 있기'와 오늘 종가 대비 평균으로 비교.
"""
from __future__ import annotations

import math
import statistics

BUY_W, BUY_H = 5, 20
STUDY_VER = 2               # 결과 형식·방법이 바뀌면 올림 → PC 가 다음 기회에 다시 검증
SELL_W = 10
COST = {"KR": (0.00015, 0.00015 + 0.0015), "US": (0.0001, 0.0001)}       # (매수 비용, 매도 비용) 비율

BUY_METHODS = {
    "now": "지금 사기 (다음 날 시가)",
    "ma20": "20일 이동평균까지 기다리기",
    "atr05": "종가 − 하루 변동폭 0.5배",
    "atr1": "종가 − 하루 변동폭 1배",
    "low5": "최근 5일 저점",
    "bb": "볼린저 하단 (20일 평균 − 2표준편차)",
}
SELL_METHODS = {
    "now": "지금 팔기 (다음 날 시가)",
    "hold": f"{SELL_W}일 들고 있다 팔기",
    "atr1": "종가 + 하루 변동폭 1배",
    "atr2": "종가 + 하루 변동폭 2배",
    "high20": "최근 20일 고점",
    "bbup": "볼린저 상단 (20일 평균 + 2표준편차)",
    "trail": "고점 대비 변동폭 2배 밀리면 팔기",
}


def _prep(rows: list[dict]) -> dict | None:
    rows = [r for r in rows if r.get("c") and r.get("h") and r.get("l")]
    if len(rows) < 60:
        return None
    o = [float(r.get("o") or r["c"]) for r in rows]
    h = [float(r["h"]) for r in rows]
    l = [float(r["l"]) for r in rows]
    c = [float(r["c"]) for r in rows]
    tr = [h[0] - l[0]] + [max(h[i] - l[i], abs(h[i] - c[i - 1]), abs(l[i] - c[i - 1])) for i in range(1, len(c))]
    dt = [str(r.get("t", ""))[:10] for r in rows]
    return {"o": o, "h": h, "l": l, "c": c, "tr": tr, "n": len(c), "rsi": _rsi_series(c), "dt": dt}


# ---------------------------------------------------------------------- 시장 국면 (12-11: 검증 기간이 하락장이면
# '지금 팔기'·지정가 매수처럼 하락장에서만 좋아 보이는 방법이 이긴다 → 날짜마다 표본 전체 평균으로 오른 날·내린 날을 나눠
# 두 국면 모두에서 같은 쪽으로 나와야 채택)
def market_regime(preps: list[dict], h: int, from_open: bool = True, min_n: int = 20) -> dict[str, str]:
    """날짜 → 'up'/'dn': 그날 뒤 h 일 동안 표본 종목들의 평균 수익이 + 면 up."""
    acc: dict[str, list[float]] = {}
    for p in preps:
        for d in range(p["n"] - h - 1):
            base = p["o"][d + 1] if from_open else p["c"][d]
            if base:
                acc.setdefault(p["dt"][d], []).append(p["c"][d + h] / base - 1)
    return {k: ("up" if statistics.fmean(v) > 0 else "dn") for k, v in acc.items() if len(v) >= min_n}


def _split(xs_by: list[tuple[str, float]], reg: dict | None) -> tuple[list[float], list[float]]:
    up, dn = [], []
    for dt, x in xs_by:
        g = (reg or {}).get(dt)
        if g == "up":
            up.append(x)
        elif g == "dn":
            dn.append(x)
    return up, dn


def _rsi_series(c: list[float], n: int = 14) -> list[float | None]:
    out: list[float | None] = [None] * len(c)
    if len(c) <= n:
        return out
    g = [max(c[i] - c[i - 1], 0.0) for i in range(1, len(c))]
    lo = [max(c[i - 1] - c[i], 0.0) for i in range(1, len(c))]
    ag, al = sum(g[:n]) / n, sum(lo[:n]) / n
    out[n] = 100.0 if al == 0 else 100 - 100 / (1 + ag / al)
    for i in range(n + 1, len(c)):
        ag = (ag * (n - 1) + g[i - 1]) / n
        al = (al * (n - 1) + lo[i - 1]) / n
        out[i] = 100.0 if al == 0 else 100 - 100 / (1 + ag / al)
    return out


def _atr(p, d, n=14):
    xs = p["tr"][max(0, d - n + 1):d + 1]
    return sum(xs) / len(xs)


def _ma_sd(p, d, n=20):
    xs = p["c"][d - n + 1:d + 1]
    m = sum(xs) / n
    return m, math.sqrt(sum((x - m) ** 2 for x in xs) / n)


def buy_level(p, d, m: str) -> float | None:
    """d일 종가 뒤에 걸 매수 지정가 (now 는 None = 다음 날 시가)."""
    c = p["c"][d]
    if m == "now":
        return None
    if m == "ma20":
        return min(c, _ma_sd(p, d)[0])
    if m == "atr05":
        return c - 0.5 * _atr(p, d)
    if m == "atr1":
        return c - _atr(p, d)
    if m == "low5":
        return min(c, min(p["l"][d - 4:d + 1]))
    if m == "bb":
        mu, sd = _ma_sd(p, d)
        return min(c, mu - 2 * sd)
    raise KeyError(m)


def sell_level(p, d, m: str) -> float | None:
    c = p["c"][d]
    if m in ("now", "hold", "trail"):
        return None
    if m == "atr1":
        return c + _atr(p, d)
    if m == "atr2":
        return c + 2 * _atr(p, d)
    if m == "high20":
        return max(c, max(p["h"][d - 19:d + 1]))
    if m == "bbup":
        mu, sd = _ma_sd(p, d)
        return max(c, mu + 2 * sd)
    raise KeyError(m)


def sim_buy(p, d, m: str, mk: str = "KR") -> float | None:
    """신호 하나의 수익 (못 사면 0). 끝까지 볼 자료가 없으면 None."""
    cb, cs = COST.get(mk, COST["KR"])
    if d + BUY_W + BUY_H >= p["n"]:
        return None
    L = buy_level(p, d, m)
    for j in range(d + 1, d + BUY_W + 1):
        if L is None:
            fill = p["o"][j]
        elif p["l"][j] <= L:
            fill = min(p["o"][j], L)
        else:
            continue
        ex = p["c"][j + BUY_H]
        return ex * (1 - cs) / (fill * (1 + cb)) - 1
    return 0.0


def sim_sell(p, d, m: str, mk: str = "KR") -> float | None:
    """오늘 종가 대비 실제로 받은 값 (매도 비용 뺌)."""
    _, cs = COST.get(mk, COST["KR"])
    if d + SELL_W >= p["n"]:
        return None
    c0 = p["c"][d]
    px = None
    if m == "now":
        px = p["o"][d + 1]
    elif m == "hold":
        px = p["c"][d + SELL_W]
    elif m == "trail":
        a = _atr(p, d)
        peak = c0
        for j in range(d + 1, d + SELL_W + 1):
            peak = max(peak, p["c"][j])
            if p["c"][j] < peak - 2 * a:
                px = p["c"][j]
                break
        px = px if px is not None else p["c"][d + SELL_W]
    else:
        L = sell_level(p, d, m)
        for j in range(d + 1, d + SELL_W + 1):
            if p["h"][j] >= L:
                px = max(p["o"][j], L)
                break
        px = px if px is not None else p["c"][d + SELL_W]
    return px * (1 - cs) / c0 - 1


# ---------------------------------------------------------------------- 손절 신호 (12-11 요청: 차트로 손절할지)
STOP_H = 10
STOP_CONDS = {
    "low20": "20일 저점 아래로 마감",
    "down": "20일선·60일선 아래 하락 추세",
    "trail": "20일 고점에서 하루 변동폭 2배 넘게 밀림",
    "drop2": "이틀 동안 하루 변동폭 2배 넘게 하락",
    "rsi30": "RSI 30 아래 (과매도)",
}


def stop_conds(p, d) -> set[str]:
    """d일 종가 기준으로 켜진 손절 후보 신호."""
    if d < 60:
        return set()
    c, a = p["c"][d], _atr(p, d)
    out = set()
    if c < min(p["l"][d - 20:d]):
        out.add("low20")
    ma20, ma60 = sum(p["c"][d - 19:d + 1]) / 20, sum(p["c"][d - 59:d + 1]) / 60
    if c < ma20 < ma60:
        out.add("down")
    if c < max(p["c"][d - 19:d + 1]) - 2 * a:
        out.add("trail")
    if c < p["c"][d - 2] - 2 * a:
        out.add("drop2")
    r = p["rsi"][d]
    if r is not None and r < 30:
        out.add("rsi30")
    return out


def _fwd(p, d) -> float | None:
    """신호 다음 날 시가에 파는 대신 STOP_H 일 더 들고 있었다면 (+ 면 버티는 쪽이 나았음)."""
    if d + STOP_H >= p["n"]:
        return None
    return p["c"][d + STOP_H] / p["o"][d + 1] - 1


def study_stop_rows(p) -> dict:
    """한 종목: 신호별 [버텼을 때 수익들], 그리고 모든 날의 기준값 (날짜도 같이: 국면 나누기용)."""
    ev = {k: [] for k in STOP_CONDS}
    evd = {k: [] for k in STOP_CONDS}
    base, based = [], []
    for d in range(60, p["n"]):
        f = _fwd(p, d)
        if f is None:
            break
        base.append(f)
        based.append((p["dt"][d], f))
        for k in stop_conds(p, d):
            ev[k].append(f)
            evd[k].append((p["dt"][d], f))
    return {"ev": ev, "base": base, "evd": evd, "based": based}


def _signal_study(rows_list: list, keys: dict, fn, reg: dict | None, good: str, bad: str) -> dict:
    """신호 검증 공통: 종목마다 (신호 평균 − 평소 평균), 오른 국면·내린 국면 따로도. 두 국면이 같은 쪽일 때만 판정."""
    per = {k: [] for k in keys}
    per_up = {k: [] for k in keys}
    per_dn = {k: [] for k in keys}
    pooled = {k: [] for k in keys}
    for p in rows_list:
        r = fn(p)
        if not r["base"]:
            continue
        b = statistics.fmean(r["base"])
        bu, bd = _split(r["based"], reg)
        for k, xs in r["ev"].items():
            pooled[k] += xs
            if len(xs) >= 3:
                per[k].append(statistics.fmean(xs) - b)
            eu, ed = _split(r["evd"][k], reg)
            if len(eu) >= 2 and bu:
                per_up[k].append(statistics.fmean(eu) - statistics.fmean(bu))
            if len(ed) >= 2 and bd:
                per_dn[k].append(statistics.fmean(ed) - statistics.fmean(bd))
    out = {}
    for k in keys:
        xs = per[k]
        if len(xs) < 10:
            out[k] = {"n": len(pooled[k]), "symbols": len(xs), "verdict": "모름"}
            continue
        mu = statistics.fmean(xs)
        sd = statistics.pstdev(xs)
        t = mu / (sd / math.sqrt(len(xs))) if sd else 0.0
        mu_up = statistics.fmean(per_up[k]) if len(per_up[k]) >= 5 else None
        mu_dn = statistics.fmean(per_dn[k]) if len(per_dn[k]) >= 5 else None
        both = mu_up is not None and mu_dn is not None
        if mu > 0 and t >= 2 and (not reg or (both and mu_up > 0 and mu_dn > 0)):
            v = good
        elif mu < 0 and t <= -2 and (not reg or (both and mu_up < 0 and mu_dn < 0)):
            v = bad
        elif abs(t) >= 2 and reg:
            v = "시장 따라 다름"
        else:
            v = "차이 없음"
        out[k] = {"n": len(pooled[k]), "symbols": len(xs), "vs_base": mu, "t": t, "vs_up": mu_up, "vs_dn": mu_dn,
                  "mean": statistics.fmean(pooled[k]) if pooled[k] else 0.0, "hold_mean": statistics.fmean(pooled[k]) if pooled[k] else 0.0,
                  "neg": sum(1 for x in pooled[k] if x < 0) / len(pooled[k]) if pooled[k] else 0.0,
                  "win": sum(1 for x in pooled[k] if x > 0) / len(pooled[k]) if pooled[k] else 0.0,
                  "verdict": v}
    return out


def study_stop(series: dict[str, list[dict]], reg: dict | None = None) -> dict:
    """여러 종목: 신호가 켜졌을 때 STOP_H 일 더 버틴 수익이 평소보다 나빴나. reg 가 있으면 오른 국면·내린 국면 모두 같아야."""
    preps = [p for p in (_prep(r) for r in series.values()) if p is not None]
    return _signal_study(preps, STOP_CONDS, study_stop_rows, reg, "버팀", "손절")


def stop_eval(rows: list[dict], glob_stop: dict | None, held_avg: float | None = None, stop_pct: float = 0.10) -> dict:
    """지금 이 종목에 켜진 손절 신호와, 그 신호가 과거에 어땠는지(전체 검증 · 이 종목)로 판단."""
    p = _prep(rows)
    if p is None:
        return {"verdict": "모름", "why": "일봉이 60개보다 적습니다"}
    d = p["n"] - 1
    on = stop_conds(p, d)
    own = study_stop_rows(p)
    ob = statistics.fmean(own["base"]) if own["base"] else 0.0
    items = []
    for k in sorted(on):
        g = (glob_stop or {}).get(k) or {}
        xs = own["ev"].get(k) or []
        items.append({"k": k, "label": STOP_CONDS[k], "glob": g.get("verdict"), "glob_vs": g.get("vs_base"),
                      "glob_t": g.get("t"), "glob_n": g.get("n"), "glob_hold": g.get("hold_mean"),
                      "own_n": len(xs), "own_vs": (statistics.fmean(xs) - ob) if xs else None})
    loss = (p["c"][d] / held_avg - 1) if held_avg else None
    below_stop = loss is not None and stop_pct > 0 and loss <= -stop_pct
    cut = [x for x in items if x["glob"] == "손절"]
    hold = [x for x in items if x["glob"] == "버팀"]
    if not glob_stop:
        verdict = "검증 전"
        why = "전체 검증이 아직 없어 신호만 보여 줍니다"
    elif cut:
        verdict = "손절 신호"
        why = " · ".join(x["label"] for x in cut) + " (과거에 이 신호 뒤 더 버티면 평소보다 나빴음)"
    elif hold and not below_stop:
        verdict = "버티는 쪽"
        why = " · ".join(x["label"] for x in hold) + " (과거엔 이 신호 뒤 버티는 쪽이 나았음)"
    elif below_stop:
        verdict = "손절선 아래"
        why = f"평균단가 대비 {loss * 100:.1f}% · 정해 둔 손절선 −{stop_pct * 100:.0f}% 아래"
    elif items:
        verdict = "주의"
        why = "신호는 켜졌지만 과거에 손절·버팀 어느 쪽도 뚜렷하게 낫지 않았음"
    else:
        verdict = "신호 없음"
        why = "검증한 손절 신호가 지금 하나도 켜져 있지 않음"
    return {"verdict": verdict, "why": why, "on": items, "loss": loss, "below_stop": below_stop, "h": STOP_H,
            "all": {k: STOP_CONDS[k] for k in STOP_CONDS}}


# ---------------------------------------------------------------------- 물타기 (12-11 요청)
ADD_H = 20
ADD_CONDS = {
    "pullback_up": "60일선이 오르는 중 눌림 (20일 고점에서 변동폭 2배 이상 아래)",
    "near_ma60": "오르는 60일선 근처 (변동폭 1배 안)",
    "rsi30": "RSI 30 아래 (과매도)",
    "bb_low": "볼린저 하단 아래",
    "low20": "20일 저점 아래로 마감",
    "down": "20일선·60일선 아래 하락 추세",
}


def add_conds(p, d) -> set[str]:
    if d < 65:
        return set()
    c, a = p["c"][d], _atr(p, d)
    ma20 = sum(p["c"][d - 19:d + 1]) / 20
    ma60 = sum(p["c"][d - 59:d + 1]) / 60
    ma60_prev = sum(p["c"][d - 64:d - 4]) / 60
    up = ma60 > ma60_prev
    out = set()
    if up and c < max(p["c"][d - 19:d + 1]) - 2 * a:
        out.add("pullback_up")
    if up and abs(c - ma60) <= a:
        out.add("near_ma60")
    r = p["rsi"][d]
    if r is not None and r < 30:
        out.add("rsi30")
    mu, sd = _ma_sd(p, d)
    if c < mu - 2 * sd:
        out.add("bb_low")
    if c < min(p["l"][d - 20:d]):
        out.add("low20")
    if c < ma20 < ma60:
        out.add("down")
    return out


def _fwd_buy(p, d, mk="KR") -> float | None:
    """다음 날 시가에 더 사서 ADD_H 일 들고 있었다면 (비용 뺌)."""
    if d + ADD_H >= p["n"]:
        return None
    cb, cs = COST.get(mk, COST["KR"])
    return p["c"][d + ADD_H] * (1 - cs) / (p["o"][d + 1] * (1 + cb)) - 1


def study_add_rows(p, mk="KR") -> dict:
    ev = {k: [] for k in ADD_CONDS}
    evd = {k: [] for k in ADD_CONDS}
    base, based = [], []
    for d in range(65, p["n"]):
        f = _fwd_buy(p, d, mk)
        if f is None:
            break
        base.append(f)
        based.append((p["dt"][d], f))
        for k in add_conds(p, d):
            ev[k].append(f)
            evd[k].append((p["dt"][d], f))
    return {"ev": ev, "base": base, "evd": evd, "based": based}


def study_add(series: dict[str, list[dict]], mk: str = "KR", reg: dict | None = None) -> dict:
    """신호가 켜졌을 때 더 사서 ADD_H 일 들고 있던 수익이 평소에 사는 것보다 나았나. reg 가 있으면 두 국면 모두 같아야."""
    preps = [p for p in (_prep(r) for r in series.values()) if p is not None]
    return _signal_study(preps, ADD_CONDS, lambda p: study_add_rows(p, mk), reg, "좋았음", "나빴음")


def add_eval(rows: list[dict], glob_add: dict | None, held_avg: float | None, qty: float | None,
             add_price: float | None = None, stop_verdict: str | None = None, mk: str = "KR") -> dict:
    """물타기(더 사서 평균단가 낮추기) 판단: 지금 켜진 신호의 과거 결과 + 더 샀을 때 평균단가 계산."""
    p = _prep(rows)
    if p is None or len(rows) < 66:
        return {"verdict": "모름", "why": "일봉이 부족합니다"}
    d = p["n"] - 1
    c = p["c"][d]
    on = add_conds(p, d)
    own = study_add_rows(p, mk)
    ob = statistics.fmean(own["base"]) if own["base"] else 0.0
    items = []
    for k in sorted(on):
        g = (glob_add or {}).get(k) or {}
        xs = own["ev"].get(k) or []
        items.append({"k": k, "label": ADD_CONDS[k], "glob": g.get("verdict"), "glob_vs": g.get("vs_base"),
                      "glob_t": g.get("t"), "glob_mean": g.get("mean"), "glob_win": g.get("win"),
                      "own_n": len(xs), "own_vs": (statistics.fmean(xs) - ob) if xs else None})
    loss = (c / held_avg - 1) if held_avg else None
    bad = [x for x in items if x["glob"] == "나빴음"]
    good = [x for x in items if x["glob"] == "좋았음"]
    if loss is not None and loss >= 0:
        verdict, why = "물타기 아님", "지금 수익 중이라 더 사는 것은 물타기가 아니라 추가 매수입니다"
    elif stop_verdict in ("손절 신호", "손절선 아래"):
        verdict, why = "비추천", f"손절 판단이 '{stop_verdict}' 입니다. 빠지는 종목에 더 넣으면 손실이 커집니다"
    elif not glob_add:
        verdict, why = "검증 전", "전체 검증이 아직 없어 신호만 보여 줍니다"
    elif bad:
        verdict = "비추천"
        why = " · ".join(x["label"] for x in bad) + " (과거에 이 상태에서 더 사면 평소보다 나빴음)"
    elif good:
        verdict = "고려 가능"
        why = " · ".join(x["label"] for x in good) + " (과거에 이 상태에서 더 사면 평소보다 나았음)"
    elif items:
        verdict, why = "근거 약함", "신호는 켜졌지만 과거에 더 사는 쪽이 뚜렷하게 낫지 않았음"
    else:
        verdict, why = "근거 없음", "검증한 물타기 신호가 지금 하나도 켜져 있지 않음"
    sims = []
    px = add_price or c
    if held_avg and qty:
        for frac, lab in ((0.5, "지금의 절반만큼"), (1.0, "지금만큼")):
            q2 = max(1, int(qty * frac))
            avg2 = (held_avg * qty + px * q2) / (qty + q2)
            sims.append({"label": lab, "qty": q2, "cost": px * q2, "avg": avg2, "need": avg2 / c - 1,
                         "need_before": held_avg / c - 1})
    return {"verdict": verdict, "why": why, "on": items, "loss": loss, "price": px, "sims": sims, "h": ADD_H}


def _stats(xs: list[float]) -> dict:
    if not xs:
        return {"n": 0}
    mu = statistics.fmean(xs)
    sd = statistics.pstdev(xs) if len(xs) > 1 else 0.0
    return {"n": len(xs), "mean": mu, "win": sum(1 for x in xs if x > 0) / len(xs), "sd": sd}


def study_rows(rows: list[dict], mk: str = "KR", start: int = 40, reg_buy: dict | None = None,
               reg_sell: dict | None = None) -> dict:
    """한 종목: 방법별 결과 {'buy': {m: stats+fill}, 'sell': {m: stats}} (국면을 주면 오른·내린 국면 평균도)."""
    p = _prep(rows)
    if p is None:
        return {}
    out = {"buy": {}, "sell": {}}
    for m in BUY_METHODS:
        xs, xd, fills = [], [], 0
        for d in range(start, p["n"]):
            r = sim_buy(p, d, m, mk)
            if r is None:
                break
            xs.append(r)
            xd.append((p["dt"][d], r))
            fills += r != 0.0
        st = _stats(xs)
        st["fill"] = fills / len(xs) if xs else 0.0
        if reg_buy:
            u, dn = _split(xd, reg_buy)
            st["mean_up"], st["mean_dn"] = (statistics.fmean(u) if u else None), (statistics.fmean(dn) if dn else None)
        out["buy"][m] = st
    for m in SELL_METHODS:
        xs, xd = [], []
        for d in range(start, p["n"]):
            r = sim_sell(p, d, m, mk)
            if r is None:
                break
            xs.append(r)
            xd.append((p["dt"][d], r))
        st = _stats(xs)
        if reg_sell:
            u, dn = _split(xd, reg_sell)
            st["mean_up"], st["mean_dn"] = (statistics.fmean(u) if u else None), (statistics.fmean(dn) if dn else None)
        out["sell"][m] = st
    return out


def study_many(series: dict[str, list[dict]], mk: str = "KR") -> dict:
    """여러 종목을 합쳐 방법별 평균. 종목마다 같은 무게 (종목 평균의 평균) + 신호 전체 평균."""
    per: dict[str, dict[str, list]] = {"buy": {m: [] for m in BUY_METHODS}, "sell": {m: [] for m in SELL_METHODS}}
    per_up: dict[str, dict[str, list]] = {"buy": {m: [] for m in BUY_METHODS}, "sell": {m: [] for m in SELL_METHODS}}
    per_dn: dict[str, dict[str, list]] = {"buy": {m: [] for m in BUY_METHODS}, "sell": {m: [] for m in SELL_METHODS}}
    fills = {m: [] for m in BUY_METHODS}
    n_sym = 0
    preps = [p for p in (_prep(r) for r in series.values()) if p is not None]
    reg_buy = market_regime(preps, BUY_H)
    reg_sell = market_regime(preps, SELL_W, from_open=False)
    reg_stop = market_regime(preps, STOP_H)
    reg_add = market_regime(preps, ADD_H)
    for sym, rows in series.items():
        r = study_rows(rows, mk, reg_buy=reg_buy, reg_sell=reg_sell)
        if not r or not r["buy"]["now"].get("n"):
            continue
        n_sym += 1
        for k in ("buy", "sell"):
            for m, st in r[k].items():
                if st.get("n"):
                    per[k][m].append(st["mean"])
                    for side, bucket in (("mean_up", per_up), ("mean_dn", per_dn)):
                        now = r[k]["now"].get(side)
                        if st.get(side) is not None and now is not None:
                            bucket[k][m].append(st[side] - now)
        for m, st in r["buy"].items():
            if st.get("n"):
                fills[m].append(st["fill"])
    out = {"market": mk, "symbols": n_sym, "buy": {}, "sell": {}}
    for k in ("buy", "sell"):
        base = per[k]["now"]
        for m, xs in per[k].items():
            if not xs:
                continue
            diffs = [a - b for a, b in zip(xs, base)]
            sd = statistics.pstdev(diffs) if len(diffs) > 1 else 0.0
            out[k][m] = {"mean": statistics.fmean(xs), "vs_now": statistics.fmean(diffs),
                         "t": (statistics.fmean(diffs) / (sd / math.sqrt(len(diffs)))) if sd else 0.0,
                         "beat": sum(1 for x in diffs if x > 0) / len(diffs),
                         "vs_up": statistics.fmean(per_up[k][m]) if per_up[k][m] else None,
                         "vs_dn": statistics.fmean(per_dn[k][m]) if per_dn[k][m] else None}
            if k == "buy":
                out[k][m]["fill"] = statistics.fmean(fills[m]) if fills[m] else 0.0
    out["best_buy"] = _pick(out["buy"])
    out["best_sell"] = _pick(out["sell"])
    out["stop"] = study_stop(series, reg_stop)
    out["add"] = study_add(series, mk, reg_add)
    out["ver"] = STUDY_VER
    up = sum(1 for v in reg_buy.values() if v == "up")
    out["regime"] = {"days": len(reg_buy), "up_days": up,
                     "mkt_mean": statistics.fmean([x for p in preps for x in [p["c"][d + BUY_H] / p["o"][d + 1] - 1
                                                   for d in range(p["n"] - BUY_H - 1)]]) if preps else None}
    return out


def _pick(tbl: dict) -> str:
    """'지금' 보다 평균이 낫고 종목 사이에서 꾸준히(t ≥ 2) 나은 방법 중 평균이 가장 큰 것. 없으면 'now'.
    국면 결과가 있으면 오른 국면·내린 국면 둘 다에서 '지금'보다 나아야 한다 (한쪽 시장에서만 좋은 방법은 안 씀)."""
    ok = [(v["mean"], m) for m, v in tbl.items() if m != "now" and v.get("vs_now", 0) > 0 and v.get("t", 0) >= 2
          and (v.get("vs_up") is None or v["vs_up"] > 0) and (v.get("vs_dn") is None or v["vs_dn"] > 0)]
    return max(ok)[1] if ok else "now"


def recommend(rows: list[dict], mk: str, glob: dict | None, held_avg: float | None = None,
              held_qty: float | None = None) -> dict:
    """이 종목의 지금 추천: 적정 매수가 · 추천 매도가 + 방법별 가격 + 근거 (전체 검증·이 종목 검증)."""
    p = _prep(rows)
    if p is None:
        return {"error": "일봉이 60개보다 적어 계산하지 않습니다"}
    d = p["n"] - 1
    own = study_rows(rows, mk)
    src = "전체" if glob and glob.get("symbols") else "종목"
    bb = (glob or {}).get("best_buy") if src == "전체" else _pick_own(own.get("buy", {}))
    bs = (glob or {}).get("best_sell") if src == "전체" else _pick_own(own.get("sell", {}))
    buys = []
    for m, label in BUY_METHODS.items():
        lv = buy_level(p, d, m)
        g = ((glob or {}).get("buy") or {}).get(m) or {}
        o = (own.get("buy") or {}).get(m) or {}
        buys.append({"m": m, "label": label, "price": lv if lv is not None else p["c"][d],
                     "glob_mean": g.get("mean"), "glob_vs_now": g.get("vs_now"), "glob_fill": g.get("fill"),
                     "own_mean": o.get("mean"), "own_fill": o.get("fill"), "own_n": o.get("n")})
    sells = []
    for m, label in SELL_METHODS.items():
        lv = sell_level(p, d, m)
        g = ((glob or {}).get("sell") or {}).get(m) or {}
        o = (own.get("sell") or {}).get(m) or {}
        sells.append({"m": m, "label": label, "price": lv,
                      "glob_mean": g.get("mean"), "glob_vs_now": g.get("vs_now"),
                      "own_mean": o.get("mean"), "own_n": o.get("n")})
    a = _atr(p, d)
    out = {"close": p["c"][d], "atr": a, "src": src, "best_buy": bb, "best_sell": bs,
           "buy": buys, "sell": sells, "buy_w": BUY_W, "buy_h": BUY_H, "sell_w": SELL_W,
           "glob_symbols": (glob or {}).get("symbols"), "glob_at": (glob or {}).get("at")}
    bp = next(x for x in buys if x["m"] == bb)
    out["buy_price"] = bp["price"]
    sp = next(x for x in sells if x["m"] == bs)
    out["sell_price"] = sp["price"]               # None 이면 '지금/들고 있기/트레일' 같은 가격 없는 방법
    if bs == "trail":
        peak = max(p["c"][-SELL_W:])
        out["sell_stop"] = peak - 2 * a
    if held_avg:
        out["held_avg"] = held_avg
    out["stop_eval"] = stop_eval(rows, (glob or {}).get("stop"), held_avg)
    if held_avg:
        out["add_eval"] = add_eval(rows, (glob or {}).get("add"), held_avg, held_qty, out.get("buy_price"),
                                   out["stop_eval"].get("verdict"), mk)
    return out


def _pick_own(tbl: dict) -> str:
    """종목 자료만 있을 때: 표본 40개 이상에서 '지금'보다 평균이 높은 방법 중 최고, 아니면 now."""
    base = (tbl.get("now") or {}).get("mean")
    if base is None:
        return "now"
    ok = [(v["mean"], m) for m, v in tbl.items() if m != "now" and v.get("n", 0) >= 40 and v["mean"] > base]
    return max(ok)[1] if ok else "now"
