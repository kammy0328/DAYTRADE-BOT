"""150일에서 고른 15분봉 설정이 그 전 3.5년(2023-01 ~ 2026-06)에도 통하는지: 진짜 표본 밖 검증."""
import asyncio, aiohttp, os, ssl, io, zipfile, json, numpy as np, pandas as pd, itertools, sys
from bt import sim, feats, signals, EXITS, GRID
ctx = ssl.create_default_context(cafile=os.path.expanduser("~/.ccr/ca-bundle.crt"))
async def fetch(sym):
    p = f"raw/m15_{sym}.json"
    if os.path.exists(p): return
    out = []
    async with aiohttp.ClientSession(trust_env=True, connector=aiohttp.TCPConnector(ssl=ctx, limit=8)) as s:
        async def one(m):
            for _ in range(4):
                try:
                    async with s.get(f"https://data.binance.vision/data/futures/um/monthly/klines/{sym}/15m/{sym}-15m-{m}.zip") as r:
                        if r.status != 200: return
                        z = zipfile.ZipFile(io.BytesIO(await r.read()))
                        for line in z.read(z.namelist()[0]).decode().splitlines():
                            q = line.split(",")
                            if q[0].isdigit(): out.append([int(q[0]) // 1000, float(q[1]), float(q[2]), float(q[3]), float(q[4]), float(q[5]), float(q[9])])
                        return
                except Exception: await asyncio.sleep(1)
        await asyncio.gather(*(one(f"{y}-{mo:02d}") for y in (2023, 2024, 2025, 2026) for mo in range(1, 13)))
    out.sort(); json.dump(out, open(p, "w")); print(sym, len(out))
def load(sym):
    df = pd.DataFrame(json.load(open(f"raw/m15_{sym}.json")), columns=["t", "o", "h", "l", "c", "v", "tb"])
    df["t"] = pd.to_datetime(df.t, unit="s"); return df.set_index("t")
def one(df, f, kind, p, ex):
    sg = signals(df, f, kind, p)
    r, ix = sim(df.o.values, df.h.values, df.l.values, df.c.values, sg, (f["atr"] * ex["a"]).values, ex["tp"], ex["tc"], bool(ex["mk"]), ex["tr"], ex["be"])
    return pd.Series(r, index=df.index[ix])
if __name__ == "__main__":
    async def _all(): await asyncio.gather(fetch("BTCUSDT"), fetch("ETHUSDT"))
    asyncio.run(_all())
    PICKS = [("breakout", dict(n=60, vk=3.0, trend=0), dict(a=3.0, tp=0.0, tc=60, mk=1, tr=2.0, be=1.0)),
             ("breakout", dict(n=60, vk=3.0, trend=1), dict(a=3.0, tp=0.0, tc=60, mk=1, tr=2.0, be=1.0)),
             ("revert", dict(n=20, k=2.0, trend=0), dict(a=3.0, tp=4.0, tc=240, mk=0, tr=0.0, be=0.0)),
             ("revert", dict(n=60, k=3.0, trend=1), dict(a=3.0, tp=0.0, tc=240, mk=1, tr=2.0, be=0.0)),
             ("breakout", dict(n=20, vk=3.0, trend=0), dict(a=1.0, tp=0.0, tc=60, mk=1, tr=2.0, be=0.0))]
    pd.set_option("display.width", 220)
    for sym in ("BTCUSDT", "ETHUSDT"):
        df = load(sym); f = feats(df)
        for kind, p, ex in PICKS:
            s = one(df, f, kind, p, ex)
            pre = s[s.index < "2026-07-10"]
            hy = (pre.groupby([pre.index.year, (pre.index.month - 1) // 6]).sum() * 100).round(1)
            eq = pre.cumsum(); dd = (eq.cummax() - eq).max() * 100
            print(sym, kind, p, "| 이전 3.5년 순익 %.1f%% 거래 %d 승률 %.0f%% MDD %.1f%% | 반기별" % (pre.sum() * 100, len(pre), (pre > 0).mean() * 100, dd), list(hy.values), "| 최근150일 %.1f%%" % (s[s.index >= "2026-07-10"].sum() * 100))
