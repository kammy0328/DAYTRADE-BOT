import asyncio, aiohttp, os, ssl, io, zipfile, json, sys
from datetime import date, timedelta
ctx = ssl.create_default_context(cafile=os.path.expanduser("~/.ccr/ca-bundle.crt"))
async def main():
    for sym in ("BTCUSDT", "ETHUSDT"):
        out, miss = [], 0
        async with aiohttp.ClientSession(trust_env=True, connector=aiohttp.TCPConnector(ssl=ctx, limit=16)) as s:
            sem = asyncio.Semaphore(16)
            async def one(d):
                nonlocal miss
                async with sem:
                    for _ in range(3):
                        try:
                            async with s.get(f"https://data.binance.vision/data/futures/um/daily/metrics/{sym}/{sym}-metrics-{d}.zip") as r:
                                if r.status != 200: miss += 1; return
                                z = zipfile.ZipFile(io.BytesIO(await r.read()))
                                for line in z.read(z.namelist()[0]).decode().splitlines()[1:]:
                                    q = line.split(",")
                                    try: out.append([q[0], float(q[2]), float(q[4] or "nan"), float(q[6] or "nan"), float(q[7] or "nan")])
                                    except (ValueError, IndexError): pass
                                return
                        except Exception: await asyncio.sleep(1)
            d0 = date(2023, 1, 1); n = (date(2026, 12, 5) - d0).days
            await asyncio.gather(*(one(d0 + timedelta(days=i)) for i in range(n)))
        out.sort(); json.dump(out, open(f"raw/met_{sym}.json", "w")); print(sym, len(out), "miss", miss, out[0][:2], out[-1][:2], flush=True)
asyncio.run(main())
