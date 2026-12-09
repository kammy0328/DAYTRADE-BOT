"""앱에 넣는 규칙 최종 확인: 주식 ETF 셋을 1/3씩, 월말 종가가 150일 평균 위인 것만 들고 아래면 그 몫은 현금성 ETF.
신호는 월말 종가, 거래는 다음 거래일 (lag=2: 다음 날 종가로 보수적으로)."""
from bt import *
fx = series("KRW=X")
def krw(s): return (s * fx.reindex(s.index).ffill()).dropna()
k = pd.concat([series("^KS11")[lambda x: x.index < "2009-05-01"] * (series("102110.KS").iloc[0] / series("^KS11")[lambda x: x.index < "2009-05-01"].iloc[-1]), series("102110.KS")]).sort_index()
k = k[~k.index.duplicated()]
KR = pd.DataFrame({"KOSPI200": k, "SP500": krw(series("SPY")), "NDX100": krw(series("QQQ"))}).sort_index().ffill()
KR = KR[KR.index >= "2004-01-01"].dropna(); KR["CASH"] = (1 + 0.03 / 252) ** np.arange(len(KR))
US = panel(["SPY", "QQQ", "EFA", "SHY"], start="2002-01-01")
out = []
for name, P, risk, cash, cost, a in (("국내 (원화, 2005~)", KR, ["KOSPI200", "SP500", "NDX100"], "CASH", 0.0007, "2005-01-01"),
                                     ("미국 (달러, 2003~)", US, ["SPY", "QQQ", "EFA"], "SHY", 0.0015, "2003-01-01")):
    for L in (150,):
        for lag in (1, 2):
            r = run(P, hold_between(strat_trend(P, risk, cash, L), P.index), cost, lag); r = r[r.index >= a]
            st = stats(r, f"{name} 추세 {L}일선 lag{lag}"); out.append(st)
            if lag == 2:
                yr = (r.groupby(r.index.year).apply(lambda x: (1 + x).prod() - 1) * 100).round(1)
                rr = yr
    bh = run(P, hold_between(strat_bh(P, risk), P.index), cost); bh = bh[bh.index >= a]
    out.append(stats(bh, f"{name} 그냥 1/3씩 보유"))
    yb = (bh.groupby(bh.index.year).apply(lambda x: (1 + x).prod() - 1) * 100).round(1)
    print(name, "연도별 (추세 / 보유):", " ".join(f"{y}:{rr[y]:+.0f}/{yb[y]:+.0f}" for y in rr.index))
print(pd.DataFrame(out).set_index("name").to_string())
