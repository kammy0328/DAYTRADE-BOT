from bt import *
# 긴 기간 확인 (원화): KOSPI 지수(^KS11, 배당 빠짐) · SPY·QQQ 원화 환산, 현금은 연 2.5% 가정
k = series("^KS11"); fx = series("KRW=X")
spy = series("SPY"); qqq = series("QQQ"); efa = series("EFA"); iwm = series("IWM")
idx = k.index.union(spy.index)
P = pd.DataFrame({"KOSPI": k, "SPY": spy * fx.reindex(spy.index).ffill(), "QQQ": qqq * fx.reindex(qqq.index).ffill()}).sort_index().ffill()
P = P[P.index >= "2004-01-01"].dropna()
P["CASH"] = (1 + 0.025 / 252) ** np.arange(len(P))
res = []
def add(name, w, p, cost, a="2005-01-01"):
    r = run(p, hold_between(w, p.index), cost); r = r[r.index >= a]
    res.append({**stats(r, name), **{y: round(((1 + r[(r.index >= y) & (r.index < str(int(y) + 7))]).prod() - 1) * 100) for y in ("2005", "2012", "2019")}})
bh = lambda p, w: pd.DataFrame(w, index=p.index).reindex(columns=p.columns, fill_value=0.0)
add("[원화] KOSPI 보유", bh(P, {"KOSPI": 1}), P, 0.0007)
add("[원화] S&P 보유", bh(P, {"SPY": 1}), P, 0.0007)
add("[원화] 셋 똑같이 보유 (KOSPI·S&P·나스닥)", strat_bh(P, ["KOSPI", "SPY", "QQQ"]), P, 0.0007)
for L in (100, 150, 200, 250):
    add(f"[원화] 주식3 {L}일선", strat_trend(P, ["KOSPI", "SPY", "QQQ"], "CASH", L), P, 0.0007)
for K, lbs in itertools.product((1, 2), ((63,), (126,), (63, 126, 252))):
    add(f"[원화] 주식3 상위{K} {'+'.join(map(str, lbs))} ma", strat_rot(P, ["KOSPI", "SPY", "QQQ"], "CASH", K, lbs, "M", "ma"), P, 0.0007)
# 미국 (달러)
U = panel(["SPY", "QQQ", "IWM", "EFA", "SHY"], start="2001-01-01")
add("[달러] SPY 보유", bh(U, {"SPY": 1}), U, 0.0015, "2003-01-01")
add("[달러] 셋 똑같이 SPY·QQQ·EFA", strat_bh(U, ["SPY", "QQQ", "EFA"]), U, 0.0015, "2003-01-01")
for L in (150, 200):
    add(f"[달러] 주식3 SPY·QQQ·EFA {L}일선", strat_trend(U, ["SPY", "QQQ", "EFA"], "SHY", L), U, 0.0015, "2003-01-01")
    add(f"[달러] 주식4 SPY·QQQ·IWM·EFA {L}일선", strat_trend(U, ["SPY", "QQQ", "IWM", "EFA"], "SHY", L), U, 0.0015, "2003-01-01")
    add(f"[달러] SPY·QQQ {L}일선", strat_trend(U, ["SPY", "QQQ"], "SHY", L), U, 0.0015, "2003-01-01")
for K in (1, 2):
    add(f"[달러] 주식4 상위{K} 63+126+252 ma", strat_rot(U, ["SPY", "QQQ", "IWM", "EFA"], "SHY", K, (63, 126, 252), "M", "ma"), U, 0.0015, "2003-01-01")
df = pd.DataFrame(res).set_index("name")
print(df.to_string())
