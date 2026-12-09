from bt import *
# 2배 레버리지 ETF (매일 2배, 연 1% 보수·차입비용 근사)를 기초지수 150/200일선 위에서만 보유
def lev(s, x=2.0, fee=0.01):
    r = s.pct_change().fillna(0) * x - fee / 252
    return (1 + r).cumprod()
k = series("^KS11"); fx = series("KRW=X"); spy = series("SPY"); qqq = series("QQQ")
res = []
def go(name, under, cost, start, cash_rate=0.025):
    P = pd.DataFrame({"U": under, "L2": lev(under)}).dropna(); P = P[P.index >= start]
    P["CASH"] = (1 + cash_rate / 252) ** np.arange(len(P))
    for L in (150, 200):
        ma = P["U"].rolling(L).mean()
        ends = month_ends(P.index)
        for freq in ("M", "D"):
            rows = []
            for d in P.index:
                if (freq == "M" and d not in ends) or pd.isna(ma.loc[d]): continue
                w = pd.Series(0.0, index=P.columns); w["L2" if P.loc[d, "U"] > ma.loc[d] else "CASH"] = 1; rows.append(w.rename(d))
            W = hold_between(pd.DataFrame(rows), P.index)
            r = run(P, W, cost); r = r[r.index >= str(int(start[:4]) + 1)]
            res.append({**stats(r, f"{name} 2배 · {L}일선 ({'월말' if freq == 'M' else '매일'} 확인)"), "trades/yr": round(W.diff().abs().sum(axis=1).sum() / 2 / (len(r) / 252), 1)})
    for col, nm in (("U", "1배 보유"), ("L2", "2배 그냥 보유")):
        W = pd.DataFrame({col: 1.0}, index=P.index).reindex(columns=P.columns, fill_value=0.0)
        r = run(P, W, cost); r = r[r.index >= str(int(start[:4]) + 1)]; res.append(stats(r, f"{name} {nm}"))
go("[원화] KOSPI", k, 0.0007, "2001-01-01")
go("[달러] S&P500", spy, 0.0015, "2001-01-01")
go("[달러] 나스닥100", qqq, 0.0015, "2001-01-01")
go("[원화] S&P500", spy * fx.reindex(spy.index).ffill(), 0.0007, "2004-01-01")
print(pd.DataFrame(res).set_index("name").to_string())
