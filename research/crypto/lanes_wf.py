"""워크포워드: 매년 초, 그 전 2년 성적으로 설정(또는 전략)을 고르고 그해에 적용. 2025·2026 평가."""
import pandas as pd, numpy as np, json
R = pd.read_pickle("lanes_grid.pkl")
def perf(tr, a, b):
    t = tr[(tr.index >= a) & (tr.index < b)]
    if len(t) == 0: return -1e9, 0.0, 0.0, 0
    eq = (1 + t.r).cumprod(); net = eq.iloc[-1] - 1; mdd = float((1 - eq / eq.cummax()).max())
    return net / (0.05 + mdd), net * 100, mdd * 100, len(t)
def wf(rows, label):
    out = []
    for y in (2025, 2026):
        a, b = pd.Timestamp(f"{y-2}-01-01"), pd.Timestamp(f"{y}-01-01")
        best = max(rows, key=lambda r: perf(r["tr"], a, b)[0])
        _, net, mdd, n = perf(best["tr"], b, pd.Timestamp(f"{y+1}-01-01"))
        out.append((y, best["kind"], best["p"], round(net, 1), round(mdd, 1), n))
    tot = (1 + out[0][3] / 100) * (1 + out[1][3] / 100) - 1
    print(f"{label:28s} 2025 {out[0][3]:+6.1f}% (MDD {out[0][4]:4.1f}, {out[0][5]}회, {out[0][1]} {out[0][2]})")
    print(f"{'':28s} 2026 {out[1][3]:+6.1f}% (MDD {out[1][4]:4.1f}, {out[1][5]}회, {out[1][1]} {out[1][2]})  두 해 합 {tot*100:+.1f}%")
for sym in ("BTC", "ETH"):
    for lane in ("spot", "fut"):
        g = R[(R.sym == sym) & (R.lane == lane)].to_dict("records")
        for kind in sorted({r["kind"] for r in g}):
            wf([r for r in g if r["kind"] == kind], f"{sym} {lane} {kind} 고정 종류")
        wf(g, f"{sym} {lane} 전략까지 자동 선택")
        print()
