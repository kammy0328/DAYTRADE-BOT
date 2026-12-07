"""스캘핑 외 신호 검증 (4년, 1시간봉): 펀딩비 극단 · 상위 트레이더 포지션 · 미결제약정 급감 · 체결 쏠림 · 개인 롱숏 비율."""
import asyncio, aiohttp, os, ssl, io, zipfile, json, numpy as np, pandas as pd
ctx = ssl.create_default_context(cafile=os.path.expanduser("~/.ccr/ca-bundle.crt"))
COST = 0.0012     # 왕복: 시장가 0.05% × 2 + 호가 차이
async def funding(sym):
    p = f"raw/fr4_{sym}.json"
    if os.path.exists(p): return
    out = []
    async with aiohttp.ClientSession(trust_env=True, connector=aiohttp.TCPConnector(ssl=ctx, limit=8)) as s:
        async def one(m):
            try:
                async with s.get(f"https://data.binance.vision/data/futures/um/monthly/fundingRate/{sym}/{sym}-fundingRate-{m}.zip") as r:
                    if r.status != 200: return
                    z = zipfile.ZipFile(io.BytesIO(await r.read()))
                    for line in z.read(z.namelist()[0]).decode().splitlines():
                        q = line.split(",")
                        if q[0].isdigit(): out.append([int(q[0]) // 1000, float(q[2])])
            except Exception as e: print(e)
        await asyncio.gather(*(one(f"{y}-{mo:02d}") for y in (2023, 2024, 2025, 2026) for mo in range(1, 13)))
    json.dump(sorted(out), open(p, "w"))
def data(sym):
    h = pd.DataFrame(json.load(open(f"raw/h1_{sym}.json")), columns=["t", "o", "h", "l", "c"]); h["t"] = pd.to_datetime(h.t, unit="s"); h = h.set_index("t")
    m = pd.DataFrame(json.load(open(f"raw/met_{sym}.json")), columns=["t", "oi", "top", "acc", "taker"]); m["t"] = pd.to_datetime(m.t); m = m.set_index("t")
    mh = m.resample("1h").last()
    fr = pd.DataFrame(json.load(open(f"raw/fr4_{sym}.json")), columns=["t", "f"]); fr["t"] = pd.to_datetime(fr.t, unit="s").dt.floor("h"); fr = fr.set_index("t").f
    d = h.join(mh, how="left"); d["fund"] = fr.reindex(d.index).ffill()
    d["taker1h"] = m.taker.resample("1h").mean().reindex(d.index)
    return d
def q(s, win, p): return s.rolling(win, min_periods=win // 2).quantile(p).shift()
def study(d, sig, H):
    o = d.o.values; idx = np.flatnonzero(sig.values != 0); s = sig.values; out = []; nxt = 0
    for i in idx:
        if i < nxt or i + 1 + H >= len(o): continue
        r = (o[i + 1 + H] / o[i + 1] - 1) * s[i]
        out.append((d.index[i], r)); nxt = i + 1 + H
    return pd.Series(dict(out), dtype=float)
def sigs(d):
    W = 24 * 30; z = lambda: pd.Series(0, index=d.index)
    S = {}
    a = z(); a[d.fund >= q(d.fund, W * 3, .95)] = -1; a[d.fund <= q(d.fund, W * 3, .05)] = 1; S["펀딩비 극단 역추세"] = a
    a = z(); a[d.top >= q(d.top, W, .95)] = 1; a[d.top <= q(d.top, W, .05)] = -1; S["상위 트레이더 따라가기"] = a
    a = z(); a[d.acc >= q(d.acc, W, .95)] = -1; a[d.acc <= q(d.acc, W, .05)] = 1; S["개인 쏠림 반대로"] = a
    oi4 = d.oi.pct_change(4); p4 = d.c.pct_change(4)
    a = z(); flush = oi4 <= q(oi4, W, .03); a[flush & (p4 < 0)] = 1; a[flush & (p4 > 0)] = -1; S["미결제약정 급감 뒤 되돌림"] = a
    a = z(); a[d.taker1h >= q(d.taker1h, W, .95)] = 1; a[d.taker1h <= q(d.taker1h, W, .05)] = -1; S["체결 쏠림 따라가기"] = a
    return S
if __name__ == "__main__":
    async def _a(): await asyncio.gather(funding("BTCUSDT"), funding("ETHUSDT"))
    asyncio.run(_a())
    rows = []
    for sym in ("BTCUSDT", "ETHUSDT"):
        d = data(sym)
        for name, sg in sigs(d).items():
            for H in (4, 12, 24):
                r = study(d, sg, H)
                if len(r) < 30: continue
                net = r - COST; y = (net.groupby(net.index.year).sum() * 100).round(1)
                rows.append(dict(sym=sym[:3], sig=name, H=H, n=len(r), gross_bp=r.mean() * 1e4, net_bp=net.mean() * 1e4, win=(net > 0).mean() * 100, tstat=r.mean() / r.std() * np.sqrt(len(r)),
                                 net_total=net.sum() * 100, **{f"y{k}": v for k, v in y.items()}))
    r = pd.DataFrame(rows); r.to_pickle("events.pkl")
    pd.set_option("display.width", 250); pd.set_option("display.max_rows", 100)
    print(r.round(1).to_string(index=False))
