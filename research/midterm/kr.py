from bt import *
COST = 0.0007   # 국내 ETF: 토스 0.015% + 체결 손해 약 0.05%
# 원화 상장 ETF. 미국 S&P500 ETF(360750)는 2020년부터라 그 전은 SPY×환율로 이어 붙임
spy_krw = panel(["SPY"], krw=("SPY",))["SPY"]
def splice(sym, proxy):
    s = series(sym); p = proxy.reindex(proxy.index)
    k = s.iloc[0] / p.reindex([s.index[0]]).ffill().iloc[0] if s.index[0] in p.index else s.iloc[0] / p[p.index <= s.index[0]].iloc[-1]
    return pd.concat([p[p.index < s.index[0]] * k, s]).sort_index()
cols = {"KOSPI200": series("069500.KS"), "KOSDAQ150": series("229200.KS"), "NASDAQ100": series("133690.KS"),
        "SP500": splice("360750.KS", spy_krw), "GOLD": series("132030.KS"), "KTB10": series("148070.KS"), "CASH": series("153130.KS")}
px = pd.DataFrame(cols).sort_index().ffill()
px = px[px.index >= "2012-03-01"].dropna(how="any") if False else px[px.index >= "2012-03-01"]
RISK_ALL = ["KOSPI200", "KOSDAQ150", "NASDAQ100", "SP500", "GOLD", "KTB10"]
res = []
def add(name, w, a="2013-06-01", px_=None):
    p = px_ if px_ is not None else px
    ww = hold_between(w, p.index)
    r = run(p.ffill(), ww, COST)
    r = r[r.index >= a]
    res.append({**stats(r, name), **{y: round(((1 + r[(r.index >= y) & (r.index < str(int(y) + 5))]).prod() - 1) * 100) for y in ("2014", "2019", "2022")}})
    return r
pxa = px.dropna()   # 코스닥150 이 있는 2015-10 이후
def bh(p, w): return pd.DataFrame(w, index=p.index).reindex(columns=p.columns, fill_value=0.0)
add("KOSPI200 보유", bh(pxa, {"KOSPI200": 1.0}), px_=pxa, a="2016-10-01")
add("S&P500(원화) 보유", bh(pxa, {"SP500": 1.0}), px_=pxa, a="2016-10-01")
add("장기 모으기 셋 똑같이 (KOSPI·S&P·금)", strat_bh(pxa, ["KOSPI200", "SP500", "GOLD"]), px_=pxa, a="2016-10-01")
for K, lbs, absf in itertools.product((1, 2, 3), ((63,), (126,), (63, 126, 252), (21, 63, 126, 252)), ("cash", "ma")):
    add(f"회전 상위{K} {'+'.join(map(str, lbs))} {absf}", strat_rot(pxa, RISK_ALL, "CASH", K, lbs, "M", absf), px_=pxa, a="2016-10-01")
for L in (150, 200):
    add(f"추세 1/N {L}일선", strat_trend(pxa, RISK_ALL, "CASH", L), px_=pxa, a="2016-10-01")
    add(f"KOSPI200 {L}일선 위만", strat_trend(pxa, ["KOSPI200"], "CASH", L), px_=pxa, a="2016-10-01")
    add(f"S&P500(원화) {L}일선 위만", strat_trend(pxa, ["SP500"], "CASH", L), px_=pxa, a="2016-10-01")
    add(f"주식3 (KOSPI·S&P·나스닥) {L}일선", strat_trend(pxa, ["KOSPI200", "SP500", "NASDAQ100"], "CASH", L), px_=pxa, a="2016-10-01")
df = pd.DataFrame(res).set_index("name").sort_values("sharpe", ascending=False)
print(df.to_string())
