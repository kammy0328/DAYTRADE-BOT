"""코인 현물(업비트, 롱만)·선물(바이낸스 1배, 롱·숏) 전략 비교. 2023-01 ~ 2026-11 시간봉.
비용: 현물 왕복 0.15%, 선물 왕복 0.12% + 펀딩비(보유 중). 설정 고르기는 앞 기간, 평가는 뒤 기간(워크포워드)."""
import json, itertools, sys, numpy as np, pandas as pd
sys.path.insert(0, ".")
from events import data
pd.set_option("display.width", 230)
SPOT_COST, FUT_COST = 0.0015, 0.0012

def hold_trades(d, sig, hold_h, stop, side_ok, cost, funding):
    """sig[i] = +1/-1 at hour i close → enter next open, hold hold_h hours, stop (fraction) intrabar."""
    o, h, l = d.o.values, d.h.values, d.l.values; f = d.fund.fillna(0).values / 8.0   # 시간당 펀딩 근사
    s = sig.values; out = []; i = 0; n = len(o)
    while i < n - 2:
        sd = s[i]
        if sd == 0 or not side_ok(sd): i += 1; continue
        e = o[i + 1]; j_end = min(i + 1 + hold_h, n - 1); px = None; why = "time"
        stp = e * (1 - stop) if sd > 0 else e * (1 + stop)
        for j in range(i + 1, j_end):
            if sd > 0 and l[j] <= stp: px = stp; why = "stop"; break
            if sd < 0 and h[j] >= stp: px = stp; why = "stop"; break
        if px is None: j = j_end; px = o[j_end]
        r = (px / e - 1) * sd - cost
        if funding: r -= sd * f[i + 1:j + 1].sum()
        out.append((d.index[i + 1], r, why)); i = j
    return pd.DataFrame(out, columns=["t", "r", "why"]).set_index("t")

def positioning(d, win_d, q, hold_h, stop, long_only, cost, funding):
    W = 24 * win_d
    hi = d.acc.rolling(W, min_periods=W // 2).quantile(1 - q); lo = d.acc.rolling(W, min_periods=W // 2).quantile(q)
    sig = pd.Series(0, index=d.index); sig[d.acc >= hi] = -1; sig[d.acc <= lo] = 1
    return hold_trades(d, sig, hold_h, stop, (lambda s: s > 0) if long_only else (lambda s: True), cost, funding)

def trend(d, tf_h, n, atr_k, long_only, cost, funding):
    """tf_h 시간봉 돈치안 n 돌파 진입, ATR×k 추적 손절 또는 반대 돌파로 청산."""
    b = d.resample(f"{tf_h}h").agg({"o": "first", "h": "max", "l": "min", "c": "last", "fund": "last"}).dropna(subset=["c"])
    tr = pd.concat([b.h - b.l, (b.h - b.c.shift()).abs(), (b.l - b.c.shift()).abs()], axis=1).max(axis=1); atr = tr.rolling(20).mean().values
    hh = b.h.rolling(n).max().shift().values; ll = b.l.rolling(n).min().shift().values
    o, h, l, c = b.o.values, b.h.values, b.l.values, b.c.values; f = b.fund.fillna(0).values / 8.0 * tf_h
    out = []; pos = 0; e = 0; stp = 0; ei = 0
    for i in range(n + 21, len(c) - 1):
        if pos:
            # 추적 손절 갱신 후 이번 봉 안에서 닿았나
            if pos > 0: stp = max(stp, c[i - 1] - atr_k * atr[i - 1]); hit = l[i] <= stp
            else: stp = min(stp, c[i - 1] + atr_k * atr[i - 1]); hit = h[i] >= stp
            rev = (pos > 0 and c[i] < ll[i]) or (pos < 0 and c[i] > hh[i])
            if hit or rev:
                px = stp if hit else o[i + 1]
                r = (px / e - 1) * pos - cost - (pos * f[ei:i + 1].sum() if funding else 0)
                out.append((b.index[ei], r, "stop" if hit else "rev")); pos = 0
        if not pos:
            if c[i] > hh[i]: pos, e, ei = 1, o[i + 1], i + 1; stp = e - atr_k * atr[i]
            elif c[i] < ll[i] and not long_only: pos, e, ei = -1, o[i + 1], i + 1; stp = e + atr_k * atr[i]
    return pd.DataFrame(out, columns=["t", "r", "why"]).set_index("t")

def vb(d, k, ma, cost):
    """변동성 돌파(현물 롱): 일봉 시가 + k×전일 범위 돌파 시 매수, 다음 날 시가 매도. ma>0 이면 시가가 ma일선 위일 때만."""
    x = d.resample("1D").agg({"o": "first", "h": "max", "l": "min", "c": "last"}).dropna()
    rng = (x.h - x.l).shift(); tgt = x.o + k * rng; hit = (x.h >= tgt) & rng.notna()
    if ma: hit &= x.o > x.c.rolling(ma).mean().shift()
    r = (x.o.shift(-1) / tgt - 1 - cost)[hit].dropna()
    return pd.DataFrame({"r": r, "why": "time"})

def stats(tr, start=None, end=None):
    t = tr if start is None else tr[(tr.index >= start) & (tr.index < end)]
    if t.empty: return dict(n=0, net=0.0, mdd=0.0, win=0.0, cagr_eq=0.0)
    eq = (1 + t.r).cumprod(); mdd = float((1 - eq / eq.cummax()).max() * 100)
    return dict(n=len(t), net=float((eq.iloc[-1] - 1) * 100), mdd=mdd, win=float((t.r > 0).mean() * 100))

def yearly(tr): return {y: round(float(((1 + g.r).prod() - 1) * 100), 1) for y, g in tr.groupby(tr.index.year)}

GRIDS = {
    "pos": [dict(win_d=w, q=qq, hold_h=hh, stop=st) for w, qq, hh, st in itertools.product((90, 180), (0.025, 0.05), (24, 48, 96), (0.08,))],
    "trend": [dict(tf_h=tf, n=n, atr_k=k) for tf, n, k in itertools.product((4, 12, 24), (20, 55), (2.5, 4.0))],
    "vb": [dict(k=k, ma=ma) for k, ma in itertools.product((0.4, 0.5, 0.6), (0, 5, 20))],
}

def run(kind, d, p, lane):
    long_only = lane == "spot"; cost = SPOT_COST if lane == "spot" else FUT_COST; fund = lane == "fut"
    if kind == "pos": return positioning(d, p["win_d"], p["q"], p["hold_h"], p["stop"], long_only, cost, fund)
    if kind == "trend": return trend(d, p["tf_h"], p["n"], p["atr_k"], long_only, cost, fund)
    return vb(d, p["k"], p["ma"], cost)

if __name__ == "__main__":
    rows = []
    for sym in ("BTCUSDT", "ETHUSDT"):
        d = data(sym)
        bh = d.c.resample("1YE").last().pct_change()
        for lane in ("spot", "fut"):
            for kind, grid in GRIDS.items():
                if kind == "vb" and lane == "fut": continue
                for p in grid:
                    tr = run(kind, d, p, lane)
                    if len(tr) < 5: continue
                    full = stats(tr); y = yearly(tr)
                    rows.append(dict(sym=sym[:3], lane=lane, kind=kind, p=json.dumps(p), **full, **{f"y{k}": v for k, v in y.items()},
                                     tr=tr))
    R = pd.DataFrame(rows); R.to_pickle("lanes_grid.pkl")
    ycols = sorted(c for c in R.columns if c.startswith("y"))
    show = R.drop(columns=["tr"])
    for (sym, lane, kind), g in show.groupby(["sym", "lane", "kind"]):
        allpos = (g[ycols].fillna(0) > 0).all(axis=1).sum()
        print(f"{sym} {lane:4s} {kind:5s} 설정 {len(g):3d} 이익 {int((g.net > 0).sum()):3d} 모든 해 + {allpos:3d} 중앙값 {g.net.median():+7.1f}% MDD중앙 {g.mdd.median():5.1f}%")
    print()
    print(show.sort_values("net", ascending=False).groupby(["sym", "lane", "kind"]).head(2).to_string(index=False, max_colwidth=60))
