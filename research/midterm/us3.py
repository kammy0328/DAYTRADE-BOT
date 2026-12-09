from bt import *
COST = 0.0015
SEC = ["XLK", "XLF", "XLE", "XLV", "XLI", "XLY", "XLP", "XLU", "XLB"]
px = panel(SEC + ["SPY", "QQQ", "EFA", "IEF", "SHY", "TLT", "GLD"], start="1999-06-01")
bh = pd.DataFrame({"SPY": 1.0}, index=px.index).reindex(columns=px.columns, fill_value=0.0)
res = []
def add(name, w, a="2002-01-01"):
    ww = hold_between(w, px.index) if len(w) < len(px) else w
    r = run(px, ww, COST); res.append({**stats(r[r.index >= a], name), **{f"{y}": round(((1 + r[(r.index >= y) & (r.index < str(int(y) + 6))]).prod() - 1) * 100) for y in ("2002", "2008", "2014", "2020")}})
add("SPY 보유", bh)
add("9섹터 똑같이", strat_bh(px, SEC))
for K, lbs in itertools.product((2, 3, 4), ((63,), (126,), (63, 126, 252), (21, 63, 126))):
    add(f"섹터 상위{K} {'+'.join(map(str, lbs))} (SPY 200일선 아래면 현금)", spy_filter := None) if False else None
def sector_rot(K, lbs, filt=True, cash="SHY"):
    w = strat_rot(px, SEC, cash, K, lbs, "M", "none")
    if filt:
        ma = px["SPY"].rolling(200).mean()
        for d in w.index:
            if px.loc[d, "SPY"] < ma.loc[d]:
                w.loc[d] = 0.0; w.loc[d, cash] = 1.0
    return w
for K, lbs, filt in itertools.product((2, 3, 4), ((63,), (126,), (63, 126, 252), (21, 63, 126)), (True, False)):
    add(f"섹터 상위{K} {'+'.join(map(str, lbs))} {'SPY필터' if filt else '필터없음'}", sector_rot(K, lbs, filt))
# GEM: SPY vs EFA 12개월, 둘 다 SHY 보다 못하면 IEF
def gem(lb=252, risk=("SPY", "EFA"), safe="IEF", cash="SHY"):
    ends = month_ends(px.index); m = px / px.shift(lb) - 1; rows = []
    for d in px.index:
        if d not in ends or pd.isna(m.loc[d, list(risk) + [cash]]).any(): continue
        w = pd.Series(0.0, index=px.columns); best = m.loc[d, list(risk)].idxmax()
        if m.loc[d, best] > m.loc[d, cash]: w[best] = 1
        else: w[safe] = 1
        rows.append(w.rename(d))
    return pd.DataFrame(rows)
add("GEM SPY/EFA→IEF 12개월", gem())
add("GEM QQQ/EFA→IEF 12개월", gem(risk=("QQQ", "EFA")))
add("GEM SPY/QQQ/EFA→IEF 6개월", gem(126, ("SPY", "QQQ", "EFA")))
add("SPY 200일선 위만", strat_trend(px, ["SPY"], "SHY", 200))
add("QQQ 200일선 위만", strat_trend(px, ["QQQ"], "SHY", 200))
df = pd.DataFrame(res).set_index("name").sort_values("CAGR%", ascending=False)
print(df.to_string())
