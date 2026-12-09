from bt import *
COST = 0.0015
A10 = ["SPY", "QQQ", "IWM", "EFA", "EEM", "TLT", "IEF", "GLD", "DBC", "VNQ"]
px = panel(A10 + ["SHY"], start="2006-06-01")
cands = {}
for K, lbs, absf in itertools.product((2, 3, 4, 5), ((63,), (126,), (63, 126, 252), (21, 63, 126, 252)), ("cash", "ma")):
    cands[f"rot{K}_{'+'.join(map(str, lbs))}_{absf}"] = hold_between(strat_rot(px, A10, "SHY", K, lbs, "M", absf), px.index)
for L in (150, 200):
    cands[f"trend{L}"] = hold_between(strat_trend(px, A10, "SHY", L), px.index)
bh = pd.DataFrame({"SPY": 1.0}, index=px.index).reindex(columns=px.columns, fill_value=0.0)
rets = {k: run(px, w, COST) for k, w in cands.items()}
R = pd.DataFrame(rets)
# 기간별
for a, b in (("2008", "2013"), ("2014", "2019"), ("2020", "2026")):
    sub = R[(R.index >= a) & (R.index <= b + "-12-31")]
    st = pd.DataFrame([stats(sub[k], k) for k in ("rot4_63+126+252_ma", "rot3_63+126+252_ma", "rot4_63+126+252_cash", "trend150")]
                      + [stats(run(px, bh, COST)[(R.index >= a) & (R.index <= b + "-12-31")], "SPY")]).set_index("name")
    print(f"== {a}~{b}"); print(st[["CAGR%", "MDD%", "sharpe", "worst1y%"]].to_string())
# 하루 늦게 (다음 날 종가)
print("== 하루 늦게 거래하면 (lag 2)")
for k in ("rot4_63+126+252_ma", "rot3_63+126+252_ma"):
    print(k, stats(run(px, cands[k], COST, lag=2)[R.index >= "2008"], k))
# 걷는 검증: 6개월마다 지난 3년 샤프 1등을 골라 다음 6개월 적용
starts = [d for d in R.index if d >= pd.Timestamp("2010-01-01")]
reb = [d for d in sorted(month_ends(R.index)) if d >= pd.Timestamp("2009-12-01") and d.month in (6, 12)]
out = []; picks = []
for i, d in enumerate(reb):
    hist = R[(R.index > d - pd.DateOffset(years=3)) & (R.index <= d)]
    sh = hist.mean() / hist.std()
    best = sh.idxmax(); picks.append((d.date(), best))
    nxt = reb[i + 1] if i + 1 < len(reb) else R.index[-1]
    out.append(R[best][(R.index > d) & (R.index <= nxt)])
wf = pd.concat(out)
print("== 걷는 검증 (지난 3년 샤프 1등 → 다음 6개월)", stats(wf, "WF"))
print("   같은 기간 SPY", stats(run(px, bh, COST)[wf.index], "SPY"))
print("   같은 기간 rot4 고정", stats(R["rot4_63+126+252_ma"][wf.index], "fixed"))
from collections import Counter; print("   고른 것:", Counter(p for _, p in picks).most_common(6))
