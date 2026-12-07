"""스캘핑 대신 시간봉 추세 추종(롱·숏)이 선물에서 통하는지: 2023-01 ~ 2026-11, 바이낸스 USDT-M 1시간봉."""
import asyncio, aiohttp, os, ssl, io, zipfile, json, numpy as np, pandas as pd, itertools
from bt import sim
ctx = ssl.create_default_context(cafile=os.path.expanduser("~/.ccr/ca-bundle.crt"))
async def fetch(sym):
    p = f"raw/h1_{sym}.json"
    if os.path.exists(p): return
    out = []
    async with aiohttp.ClientSession(trust_env=True, connector=aiohttp.TCPConnector(ssl=ctx, limit=8)) as s:
        async def one(m):
            for _ in range(4):
                try:
                    async with s.get(f"https://data.binance.vision/data/futures/um/monthly/klines/{sym}/1h/{sym}-1h-{m}.zip") as r:
                        if r.status != 200: return
                        z = zipfile.ZipFile(io.BytesIO(await r.read()))
                        for line in z.read(z.namelist()[0]).decode().splitlines():
                            q = line.split(",")
                            if q[0].isdigit(): out.append([int(q[0]) // 1000, *map(float, q[1:5])])
                        return
                except Exception: await asyncio.sleep(1)
        await asyncio.gather(*(one(f"{y}-{mo:02d}") for y in (2023, 2024, 2025, 2026) for mo in range(1, 13)))
    out.sort(); json.dump(out, open(p, "w")); print(sym, len(out))
def run(sym):
    df = pd.DataFrame(json.load(open(f"raw/h1_{sym}.json")), columns=["t", "o", "h", "l", "c"])
    df["t"] = pd.to_datetime(df.t, unit="s"); df = df.set_index("t")
    rows = []
    for tf in (1, 4):
        d = df if tf == 1 else df.resample("4h").agg({"o": "first", "h": "max", "l": "min", "c": "last"}).dropna()
        tr = pd.concat([d.h - d.l, (d.h - d.c.shift()).abs(), (d.l - d.c.shift()).abs()], axis=1).max(axis=1); atr = tr.rolling(20).mean()
        o, h, l, c = (d[x].values for x in "ohlc")
        for n, a, trail in itertools.product((20, 55, 100), (2.0, 3.0), (3.0, 5.0)):
            sg = np.zeros(len(d), np.int8)
            sg[(d.c > d.h.rolling(n).max().shift()).values] = 1; sg[(d.c < d.l.rolling(n).min().shift()).values] = -1
            r, ix = sim(o, h, l, c, sg, (atr * a).values, 0.0, 100000, False, trail / a, 0.0)
            if len(r) < 10: continue
            yrs = pd.Series(r, index=d.index[ix]).groupby(lambda t: t.year).sum() * 100
            eq = np.cumsum(r); dd = (np.maximum.accumulate(eq) - eq).max() * 100
            rows.append(dict(sym=sym, tf=tf, n=n, a=a, trail=trail, trades=len(r), net=r.sum() * 100, mdd=dd, win=(r > 0).mean() * 100, **{f"y{y}": v for y, v in yrs.items()}))
    return pd.DataFrame(rows)
if __name__ == "__main__":
    async def _all(): await asyncio.gather(fetch("BTCUSDT"), fetch("ETHUSDT"))
    asyncio.run(_all())
    r = pd.concat([run("BTCUSDT"), run("ETHUSDT")]); r.to_pickle("trend_grid.pkl")
    pd.set_option("display.width", 220)
    ycols = [c for c in r.columns if c.startswith("y")]
    for (s, tf), g in r.groupby(["sym", "tf"]):
        print(s, f"{tf}h | 설정 {len(g)} | 전체+ {(g.net > 0).sum()} | 모든 해 + {(g[ycols] > 0).all(axis=1).sum()} | 순익 중앙값 {g.net.median():.0f}% (1배, 4년) | MDD 중앙값 {g.mdd.median():.0f}% | 연도별 중앙값",
              {c: round(g[c].median(), 1) for c in ycols})
