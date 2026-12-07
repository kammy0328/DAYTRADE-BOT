"""선물 스캘핑 백테스트 (롱·숏). 수수료: 바이낸스 USDT-M 일반 등급 taker 0.05% / maker 0.02%."""
import json, sys, itertools, numpy as np, pandas as pd
from numba import njit
TAKER, MAKER, SLIP = 0.0005, 0.0002, 0.0001

def load(sym, tf=1):
    a = np.array(json.load(open(f"raw/bn_{sym}.json")))
    df = pd.DataFrame(a, columns=["t", "o", "h", "l", "c", "v", "tb"])
    df["t"] = pd.to_datetime(df["t"], unit="s"); df = df.set_index("t")
    if tf > 1:
        df = df.resample(f"{tf}min").agg({"o": "first", "h": "max", "l": "min", "c": "last", "v": "sum", "tb": "sum"}).dropna()
    return df

@njit(cache=True)
def sim(o, h, l, c, sig, sd, tp_r, tcut, maker_in, trail, be_r):
    n = len(c); rets = np.empty(n); idx = np.empty(n, np.int64); k = 0
    i = 0
    while i < n - 2:
        s = sig[i]
        if s == 0 or sd[i] <= 0 or np.isnan(sd[i]):
            i += 1; continue
        j = i + 1
        if maker_in:                      # 신호 봉 종가에 지정가 → 다음 봉에서 가격이 지나가야 체결
            px = c[i]
            if (s > 0 and l[j] >= px) or (s < 0 and h[j] <= px):
                i += 1; continue
            fin = MAKER
        else:
            px = o[j] * (1 + SLIP * s); fin = TAKER
        d = sd[i]; stop = px - s * d; tp = px + s * d * tp_r if tp_r > 0 else 0.0
        best = px; out = 0.0; fout = TAKER; e = j
        start = j if not maker_in else j   # 같은 봉에서도 스톱 확인
        for e in range(start, min(n, j + tcut + 1)):
            if s > 0:
                if l[e] <= stop: out = stop * (1 - SLIP); fout = TAKER; break
                if tp > 0 and h[e] > tp: out = tp; fout = MAKER; break
                if h[e] > best: best = h[e]
            else:
                if h[e] >= stop: out = stop * (1 + SLIP); fout = TAKER; break
                if tp > 0 and l[e] < tp: out = tp; fout = MAKER; break
                if l[e] < best: best = l[e]
            if be_r > 0 and (best - px) * s >= be_r * d:
                nb = px + s * px * (fin + TAKER)
                if (nb - stop) * s > 0: stop = nb
            if trail > 0:
                ns = best - s * trail * d
                if (ns - stop) * s > 0: stop = ns
        if out == 0.0:
            out = c[e] * (1 - SLIP * s); fout = TAKER
        rets[k] = (out / px - 1) * s - fin - fout; idx[k] = i; k += 1
        i = e + 1
    return rets[:k], idx[:k]

def feats(df):
    c, h, l, v = df.c, df.h, df.l, df.v
    tr = pd.concat([h - l, (h - c.shift()).abs(), (l - c.shift()).abs()], axis=1).max(axis=1)
    f = {"atr": tr.rolling(14).mean()}
    for n in (10, 20, 60):
        f[f"hh{n}"] = h.rolling(n).max().shift(); f[f"ll{n}"] = l.rolling(n).min().shift()
        f[f"va{n}"] = v.rolling(n).mean().shift()
        m = c.rolling(n).mean(); s = c.rolling(n).std()
        f[f"z{n}"] = (c - m) / s
    for n in (50, 200, 800):
        f[f"ema{n}"] = c.ewm(span=n, adjust=False).mean()
    d = c.diff(); up = d.clip(lower=0).rolling(7).mean(); dn = (-d.clip(upper=0)).rolling(7).mean()
    f["rsi"] = 100 - 100 / (1 + up / dn)
    f["imb"] = (2 * df.tb / v - 1).rolling(3).mean()      # 매수 체결 비중 (taker buy)
    return pd.DataFrame(f)

def signals(df, f, kind, p):
    c = df.c; z = np.zeros(len(c), np.int8)
    if kind == "breakout":
        n, vk = p["n"], p["vk"]
        lo = (c > f[f"hh{n}"]) & (df.v > vk * f[f"va{n}"]); sh = (c < f[f"ll{n}"]) & (df.v > vk * f[f"va{n}"])
        if p.get("trend"): lo &= c > f["ema200"]; sh &= c < f["ema200"]
    elif kind == "revert":
        n, k = p["n"], p["k"]
        lo = f[f"z{n}"] < -k; sh = f[f"z{n}"] > k
        if p.get("trend"): lo &= f["ema200"] > f["ema800"]; sh &= f["ema200"] < f["ema800"]
    elif kind == "pullback":
        lo = (f["ema50"] > f["ema200"]) & (f["ema200"] > f["ema800"]) & (f["rsi"] < p["r"])
        sh = (f["ema50"] < f["ema200"]) & (f["ema200"] < f["ema800"]) & (f["rsi"] > 100 - p["r"])
    elif kind == "flow":
        lo = (f["imb"] > p["q"]) & (c > f["hh10"]); sh = (f["imb"] < -p["q"]) & (c < f["ll10"])
    z[lo.values] = 1; z[sh.values] = -1
    return z

def stats(r, ix, n, split):
    if len(r) < 20: return None
    eq = np.cumsum(r); dd = (np.maximum.accumulate(eq) - eq).max()
    a = r[ix < split]; b = r[ix >= split]
    g = r[r > 0].sum(); ls = -r[r < 0].sum()
    return {"n": len(r), "net": r.sum() * 100, "avg_bp": r.mean() * 1e4, "win": (r > 0).mean() * 100, "pf": g / ls if ls else 9.9,
            "mdd": dd * 100, "is": a.sum() * 100, "oos": b.sum() * 100, "n_oos": len(b)}

GRID = {
    "breakout": [dict(n=n, vk=vk, trend=t) for n in (10, 20, 60) for vk in (1.5, 3.0) for t in (0, 1)],
    "revert": [dict(n=n, k=k, trend=t) for n in (20, 60) for k in (2.0, 2.5, 3.0) for t in (0, 1)],
    "pullback": [dict(r=r) for r in (15, 25)],
    "flow": [dict(q=q) for q in (0.3, 0.5)],
}
EXITS = [dict(a=a, tp=tp, tc=tc, mk=mk, tr=tr, be=be) for a in (1.0, 2.0, 3.0) for tp in (0.0, 1.0, 2.0, 4.0)
         for tc in (10, 60, 240) for mk in (0, 1) for tr in (0.0, 2.0) for be in (0.0, 1.0) if not (tp == 0 and tr == 0)]

def run(sym, tf):
    df = load(sym, tf); f = feats(df)
    o, h, l, c = (df[x].values for x in "ohlc"); n = len(c); split = int(n * 2 / 3)
    rows = []
    for kind, ps in GRID.items():
        for p in ps:
            sg = signals(df, f, kind, p)
            for ex in EXITS:
                sd = (f["atr"] * ex["a"]).values
                r, ix = sim(o, h, l, c, sg, sd, ex["tp"], ex["tc"], bool(ex["mk"]), ex["tr"], ex["be"])
                st = stats(r, ix, n, split)
                if st: rows.append({"sym": sym, "tf": tf, "kind": kind, **{f"p_{k}": v for k, v in p.items()}, **ex, **st})
    return pd.DataFrame(rows)

if __name__ == "__main__":
    out = []
    for sym in ("BTCUSDT", "ETHUSDT"):
        for tf in (1, 5, 15):
            d = run(sym, tf); out.append(d)
            print(sym, tf, len(d), "configs | profitable in-sample:", (d["is"] > 0).sum(), "| both IS&OOS>0:", ((d["is"] > 0) & (d["oos"] > 0)).sum(),
                  "| median net %.1f%%" % d.net.median(), flush=True)
    pd.concat(out).to_pickle("scalp_grid.pkl")
