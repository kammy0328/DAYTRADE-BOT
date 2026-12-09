from bt import *
import sys
COST = 0.0015   # 미국: 토스 0.1% + 체결 손해 0.05% (한 방향, 매매한 비중에 곱함)
A10 = ["SPY", "QQQ", "IWM", "EFA", "EEM", "TLT", "IEF", "GLD", "DBC", "VNQ"]
px = panel(A10 + ["SHY"], start="2006-06-01")
res = []
def add(name, w, lag=1):
    ww = hold_between(w, px.index)
    r = run(px, ww, COST, lag)
    st = stats(r[r.index >= "2008-01-01"], name)
    st["turn/yr"] = round(ww.diff().abs().sum(axis=1).sum() / st["yrs"], 1)
    res.append(st); return r
add("SPY 보유", pd.DataFrame({"SPY": 1.0}, index=px.index).reindex(columns=px.columns, fill_value=0.0))
add("10자산 똑같이 (월)", strat_bh(px, A10))
add("60/40 SPY/IEF", pd.DataFrame({"SPY": .6, "IEF": .4}, index=px.index).reindex(columns=px.columns, fill_value=0.0))
for L in (150, 200, 250):
    add(f"추세 1/N {L}일선 (월)", strat_trend(px, A10, "SHY", L))
add("추세 1/N 200일선 (주)", strat_trend(px, A10, "SHY", 200, "W"))
for K, lbs, fr, absf in itertools.product((1, 2, 3, 4), ((63,), (126,), (252,), (63, 126, 252), (21, 63, 126, 252)), ("M",), ("cash", "ma")):
    add(f"회전 상위{K} {'+'.join(map(str, lbs))} {absf}", strat_rot(px, A10, "SHY", K, lbs, fr, absf))
add("회전 상위3 혼합 cash (주)", strat_rot(px, A10, "SHY", 3, (63, 126, 252), "W", "cash"))
add("회전 상위3 혼합 cash 변동성역가중", strat_rot(px, A10, "SHY", 3, (63, 126, 252), "M", "cash", inv_vol=True))
add("SPY RSI2<10 200일선", strat_rsi2(px, "SPY"))
add("QQQ RSI2<10 200일선", strat_rsi2(px, "QQQ"))
add("SPY 200일선 위만", strat_trend(px, ["SPY"], "SHY", 200))
df = pd.DataFrame(res).set_index("name").sort_values("sharpe", ascending=False)
print(df.head(25).to_string()); print("..."); print(df.tail(8).to_string())
print(df.loc[["SPY 보유", "10자산 똑같이 (월)", "60/40 SPY/IEF", "SPY 200일선 위만"]].to_string())
