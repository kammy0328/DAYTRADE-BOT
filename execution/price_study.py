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
    return {"o": o, "h": h, "l": l, "c": c, "tr": tr, "n": len(c)}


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


def _stats(xs: list[float]) -> dict:
    if not xs:
        return {"n": 0}
    mu = statistics.fmean(xs)
    sd = statistics.pstdev(xs) if len(xs) > 1 else 0.0
    return {"n": len(xs), "mean": mu, "win": sum(1 for x in xs if x > 0) / len(xs), "sd": sd}


def study_rows(rows: list[dict], mk: str = "KR", start: int = 40) -> dict:
    """한 종목: 방법별 결과 {'buy': {m: stats+fill}, 'sell': {m: stats}}."""
    p = _prep(rows)
    if p is None:
        return {}
    out = {"buy": {}, "sell": {}}
    for m in BUY_METHODS:
        xs, fills = [], 0
        for d in range(start, p["n"]):
            r = sim_buy(p, d, m, mk)
            if r is None:
                break
            xs.append(r)
            fills += r != 0.0
        st = _stats(xs)
        st["fill"] = fills / len(xs) if xs else 0.0
        out["buy"][m] = st
    for m in SELL_METHODS:
        xs = []
        for d in range(start, p["n"]):
            r = sim_sell(p, d, m, mk)
            if r is None:
                break
            xs.append(r)
        out["sell"][m] = _stats(xs)
    return out


def study_many(series: dict[str, list[dict]], mk: str = "KR") -> dict:
    """여러 종목을 합쳐 방법별 평균. 종목마다 같은 무게 (종목 평균의 평균) + 신호 전체 평균."""
    per: dict[str, dict[str, list]] = {"buy": {m: [] for m in BUY_METHODS}, "sell": {m: [] for m in SELL_METHODS}}
    fills = {m: [] for m in BUY_METHODS}
    n_sym = 0
    for sym, rows in series.items():
        r = study_rows(rows, mk)
        if not r or not r["buy"]["now"].get("n"):
            continue
        n_sym += 1
        for k in ("buy", "sell"):
            for m, st in r[k].items():
                if st.get("n"):
                    per[k][m].append(st["mean"])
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
                         "beat": sum(1 for x in diffs if x > 0) / len(diffs)}
            if k == "buy":
                out[k][m]["fill"] = statistics.fmean(fills[m]) if fills[m] else 0.0
    out["best_buy"] = _pick(out["buy"])
    out["best_sell"] = _pick(out["sell"])
    return out


def _pick(tbl: dict) -> str:
    """'지금' 보다 평균이 낫고 종목 사이에서 꾸준히(t ≥ 2) 나은 방법 중 평균이 가장 큰 것. 없으면 'now'."""
    ok = [(v["mean"], m) for m, v in tbl.items() if m != "now" and v.get("vs_now", 0) > 0 and v.get("t", 0) >= 2]
    return max(ok)[1] if ok else "now"


def recommend(rows: list[dict], mk: str, glob: dict | None, held_avg: float | None = None) -> dict:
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
    return out


def _pick_own(tbl: dict) -> str:
    """종목 자료만 있을 때: 표본 40개 이상에서 '지금'보다 평균이 높은 방법 중 최고, 아니면 now."""
    base = (tbl.get("now") or {}).get("mean")
    if base is None:
        return "now"
    ok = [(v["mean"], m) for m, v in tbl.items() if m != "now" and v.get("n", 0) >= 40 and v["mean"] > base]
    return max(ok)[1] if ok else "now"
