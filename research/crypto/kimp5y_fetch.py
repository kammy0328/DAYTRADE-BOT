"""김프 5년 검증용 시세 받기 (공개 시세만): 업비트 BTC·ETH·USDT, OKX BTC·ETH 무기한, 바이낸스 펀딩비, 원/달러. 결과는 raw5y/ (저장소에 안 올림).
실행: python kimp5y_fetch.py → python kimp5y.py"""
import os
os.environ["TZ"] = "UTC"
import time
time.tzset()
import json, time, sys, urllib.request, concurrent.futures as cf, zipfile, io
UA = {"User-Agent": "Mozilla/5.0"}
def get(u, n=5):
    for i in range(n):
        try:
            with urllib.request.urlopen(urllib.request.Request(u, headers=UA), timeout=15) as r: return r.read()
        except Exception as e:
            err = e; time.sleep(0.6*(i+1))
    raise err
START = 1640995200; NOW = int(time.time())//3600*3600
def upbit(market):
    out = {}; to = None
    while True:
        u = f"https://api.upbit.com/v1/candles/minutes/60?market={market}&count=200" + (f"&to={to}" if to else "")
        rows = json.loads(get(u))
        if not rows: break
        for c in rows:
            t = int(time.mktime(time.strptime(c["candle_date_time_utc"], "%Y-%m-%dT%H:%M:%S"))); out[t] = (c["opening_price"], c["high_price"], c["low_price"], c["trade_price"])
        to = rows[-1]["candle_date_time_utc"] + "Z"
        if min(out) <= START: break
        time.sleep(0.11)
    return out
def okx(inst="BTC-USDT-SWAP"):
    out = {}; ends = list(range(START + 100*3600, NOW + 100*3600, 100*3600))
    def one(e):
        time.sleep(0.25)
        return json.loads(get(f"https://www.okx.com/api/v5/market/history-candles?instId={inst}&bar=1H&limit=100&after={e*1000}"))["data"]
    with cf.ThreadPoolExecutor(3) as ex:
        for rows in ex.map(one, ends):
            for c in rows: out[int(c[0])//1000] = tuple(map(float, c[1:5]))
    return out
def yahoo(iv, rng):
    r = json.loads(get(f"https://query1.finance.yahoo.com/v8/finance/chart/KRW=X?interval={iv}&range={rng}"))["chart"]["result"][0]
    return {t: v for t, v in zip(r["timestamp"], r["indicators"]["quote"][0]["close"]) if v}
def fund():
    out = {}
    for y in range(2022, 2027):
        for m in range(1, 13):
            try: z = zipfile.ZipFile(io.BytesIO(get(f"https://data.binance.vision/data/futures/um/monthly/fundingRate/BTCUSDT/BTCUSDT-fundingRate-{y}-{m:02d}.zip", 2)))
            except Exception: continue
            for l in z.read(z.namelist()[0]).decode().splitlines()[1:]:
                a = l.split(","); out[int(a[0])//3600000*3600] = float(a[2])
    return out


if __name__ == "__main__":
    os.makedirs("raw5y", exist_ok=True)
    for name, fn in (("fxh", lambda: yahoo("1h", "2y")), ("fxd", lambda: yahoo("1d", "5y")), ("fund", fund), ("up", lambda: upbit("KRW-BTC")),
                     ("okx", okx), ("usdt", lambda: upbit("KRW-USDT")), ("up_eth", lambda: upbit("KRW-ETH")), ("okx_eth", lambda: okx("ETH-USDT-SWAP"))):
        d = fn()
        json.dump(d, open(f"raw5y/{name}.json", "w"))
        print(name, len(d))
