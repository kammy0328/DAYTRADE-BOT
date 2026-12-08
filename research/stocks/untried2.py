"""안 써 본 매매법 2차: 변동성 돌파(코인), BTC-ETH 페어, 오버나잇, 월말·월초, 지수 장중 모멘텀."""
import json, subprocess, numpy as np, pandas as pd, itertools
pd.set_option("display.width", 220)
def h1(sym):
    d = pd.DataFrame(json.load(open(f"raw/h1_{sym}.json")), columns=["t", "o", "h", "l", "c"]); d["t"] = pd.to_datetime(d.t, unit="s"); return d.set_index("t")
def yearly(r): return (r.groupby(r.index.year).sum() * 100).round(1).to_dict()
def mdd(r): eq = r.cumsum(); return float((eq.cummax() - eq).max() * 100)
# ---- 1) 변동성 돌파 (래리 윌리엄스): 당일 시가 + k × 전일 변동폭 돌파 시 매수 → 다음 날 시가 매도. 현물 롱만.
print("== 변동성 돌파 (현물, 왕복 비용 0.15%: 업비트 0.05%×2 + 체결 손해)")
for sym in ("BTCUSDT", "ETHUSDT"):
    h = h1(sym); d = h.resample("1D").agg({"o": "first", "h": "max", "l": "min", "c": "last"}).dropna()
    rng = (d.h - d.l).shift(); ma5 = d.c.rolling(5).mean().shift(); nxt = d.o.shift(-1)
    for k, filt in itertools.product((0.3, 0.5, 0.7), (False, True)):
        tgt = d.o + k * rng; hit = (d.h >= tgt) & rng.notna()
        if filt: hit &= d.o > ma5
        r = (nxt / tgt - 1 - 0.0015)[hit].dropna()
        print(f"  {sym[:3]} k={k} {'5일선 위만' if filt else '필터 없음 '} 거래 {len(r):4d} 순익 {r.sum()*100:+7.1f}% 승률 {(r>0).mean()*100:3.0f}% MDD {mdd(r):5.1f}% 연도별 {yearly(r)}")
# ---- 2) BTC-ETH 페어: 비율의 z 가 ±2 면 벌어진 쪽 매도·반대쪽 매수, 0 으로 돌아오면 정리 (선물, 왕복 비용 0.24%)
print("== BTC-ETH 페어 (선물 롱·숏, 양쪽 왕복 0.24%)")
b, e = h1("BTCUSDT").c, h1("ETHUSDT").c; lr = np.log(e / b).dropna()
for win, zin in itertools.product((24 * 7, 24 * 30, 24 * 90), (2.0, 2.5)):
    z = ((lr - lr.rolling(win).mean()) / lr.rolling(win).std()).values; v = lr.values; out = []; pos = 0; ent = 0; ei = 0
    for i in range(win, len(v)):
        if pos == 0 and abs(z[i]) >= zin: pos = -np.sign(z[i]); ent = v[i]; ei = i
        elif pos != 0 and (z[i] * pos >= 0 or i - ei > win):
            out.append((lr.index[ei], pos * (v[i] - ent) - 0.0024)); pos = 0
    r = pd.Series(dict(out))
    print(f"  기간 {win//24:3d}일 z {zin}: 거래 {len(r):4d} 순익 {r.sum()*100:+7.1f}% 승률 {(r>0).mean()*100:3.0f}% MDD {mdd(r):5.1f}% 연도별 {yearly(r)}")
# ---- 3) 일봉 효과: 오버나잇(종가→다음 시가), 장중(시가→종가), 월말·월초 (야후 5년 일봉)
def ydaily(sym, rng="5y", itv="1d"):
    out = subprocess.run(["curl", "-s", "-m", "25", "-A", "Mozilla/5.0", f"https://query1.finance.yahoo.com/v8/finance/chart/{sym}?interval={itv}&range={rng}"], capture_output=True, text=True).stdout
    r = json.loads(out)["chart"]["result"][0]; q = r["indicators"]["quote"][0]
    d = pd.DataFrame({"o": q["open"], "h": q["high"], "l": q["low"], "c": q["close"]}, index=pd.to_datetime(r["timestamp"], unit="s") + pd.Timedelta(seconds=r["meta"].get("gmtoffset", 0))).dropna()
    return d
print("== 지수 ETF 일봉 효과 (5년). 비용: 미국 왕복 0.2%, 국내 ETF 왕복 0.03%")
for name, sym, cost in (("SPY", "SPY", 0.002), ("QQQ", "QQQ", 0.002), ("KODEX 200", "069500.KS", 0.0003), ("KODEX 코스닥150", "229200.KS", 0.0003)):
    try:
        d = ydaily(sym)
    except Exception as ex:
        print("  ", name, "실패", ex); continue
    on = (d.o.shift(-1) / d.c - 1).dropna(); intr = (d.c / d.o - 1)
    dom = d.index.day; last3 = pd.Series(d.index, index=d.index).groupby([d.index.year, d.index.month]).rank(ascending=False) <= 1
    first3 = pd.Series(d.index, index=d.index).groupby([d.index.year, d.index.month]).rank() <= 3
    tom = (d.c / d.c.shift() - 1)[(last3 | first3)]
    print(f"  {name:<14} 오버나잇 1회 평균 {on.mean()*1e4:+5.1f}bp → 비용 뒤 {(on.mean()-cost)*1e4:+5.1f}bp (5년 합계 {(on-cost).sum()*100:+6.1f}%) | 장중 평균 {intr.mean()*1e4:+5.1f}bp | "
          f"월말 1일+월초 3일 평균 {tom.mean()*1e4:+5.1f}bp vs 평소 {(d.c/d.c.shift()-1).mean()*1e4:+5.1f}bp")
# ---- 4) 지수 장중 모멘텀: 첫 1시간 방향대로 마지막 1시간 매매 (야후 2년 1시간봉)
print("== 지수 장중 모멘텀: 첫 1시간이 오르면 마지막 1시간 매수 (2년)")
for name, sym, cost in (("SPY", "SPY", 0.002), ("QQQ", "QQQ", 0.002), ("KODEX 200", "069500.KS", 0.0003)):
    try:
        d = ydaily(sym, "730d", "1h")
    except Exception as ex:
        print("  ", name, "실패", ex); continue
    g = d.groupby(d.index.date)
    rows = [(k, x.c.iloc[0] / x.o.iloc[0] - 1, x.c.iloc[-1] / x.o.iloc[-1] - 1) for k, x in g if len(x) >= 6]
    f = pd.DataFrame(rows, columns=["d", "first", "last"]).set_index("d")
    up = f[f["first"] > 0.003]["last"]; dn = f[f["first"] < -0.003]["last"]
    print(f"  {name:<10} 첫 시간 +0.3% 이상인 날 {len(up)}일: 마지막 시간 평균 {up.mean()*1e4:+5.1f}bp, 비용 뒤 {(up.mean()-cost)*1e4:+5.1f}bp | 첫 시간 -0.3% 이하 {len(dn)}일: 마지막 시간 평균 {dn.mean()*1e4:+5.1f}bp")
