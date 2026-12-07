import asyncio, aiohttp, os, ssl, io, zipfile, json, sys
from datetime import datetime, timedelta, timezone, date
ctx = ssl.create_default_context(cafile=os.path.expanduser("~/.ccr/ca-bundle.crt"))
END = date(2026, 12, 6); DAYS = 150
async def get(s, url, raw=False, tries=5):
    for i in range(tries):
        try:
            async with s.get(url) as r:
                if r.status == 200: return await (r.read() if raw else r.json(content_type=None))
                if r.status == 404: return None
                if r.status == 429: await asyncio.sleep(1 + i)
        except Exception: pass
        await asyncio.sleep(0.5 * (i + 1))
    return None
async def binance(s, sym):
    out = []
    sem = asyncio.Semaphore(6)
    async def one(d):
        async with sem:
            b = await get(s, f"https://data.binance.vision/data/futures/um/daily/klines/{sym}/1m/{sym}-1m-{d}.zip", raw=True)
        if not b: print("miss", sym, d); return
        z = zipfile.ZipFile(io.BytesIO(b))
        for line in z.read(z.namelist()[0]).decode().splitlines():
            p = line.split(",")
            if not p[0].isdigit(): continue
            out.append([int(p[0]) // 1000, float(p[1]), float(p[2]), float(p[3]), float(p[4]), float(p[5]), float(p[9])])
    await asyncio.gather(*(one(END - timedelta(days=i)) for i in range(DAYS)))
    out.sort(); json.dump(out, open(f"raw/bn_{sym}.json", "w")); print(sym, len(out))
    fr = []
    months = sorted({(END - timedelta(days=i)).strftime("%Y-%m") for i in range(DAYS)})
    for m in months:
        b = await get(s, f"https://data.binance.vision/data/futures/um/monthly/fundingRate/{sym}/{sym}-fundingRate-{m}.zip", raw=True)
        if not b: print("no funding", m); continue
        z = zipfile.ZipFile(io.BytesIO(b))
        for line in z.read(z.namelist()[0]).decode().splitlines():
            p = line.split(",")
            if p[0].isdigit(): fr.append([int(p[0]) // 1000, float(p[2])])
    json.dump(sorted(fr), open(f"raw/fr_{sym}.json", "w")); print("funding", sym, len(fr))
async def upbit(s, mkt):
    out = {}
    to = datetime(END.year, END.month, END.day, tzinfo=timezone.utc) + timedelta(days=1)
    start = to - timedelta(days=DAYS)
    while to > start:
        d = await get(s, f"https://api.upbit.com/v1/candles/minutes/1?market={mkt}&count=200&to={to.strftime('%Y-%m-%dT%H:%M:%S')}Z")
        if not d: print("upbit stop", mkt, to); break
        for c in d:
            t = int(datetime.fromisoformat(c["candle_date_time_utc"]).replace(tzinfo=timezone.utc).timestamp())
            out[t] = [t, c["opening_price"], c["high_price"], c["low_price"], c["trade_price"], c["candle_acc_trade_volume"]]
        to = datetime.fromtimestamp(min(out), timezone.utc)
        await asyncio.sleep(0.11)
    rows = sorted(out.values()); json.dump(rows, open(f"raw/up_{mkt}.json", "w")); print(mkt, len(rows))
async def main():
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=40), trust_env=True, connector=aiohttp.TCPConnector(ssl=ctx, limit=12)) as s:
        await asyncio.gather(binance(s, "BTCUSDT"), binance(s, "ETHUSDT"), upbit(s, "KRW-BTC"), upbit(s, "KRW-USDT"))
asyncio.run(main())
