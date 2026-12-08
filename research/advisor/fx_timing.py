"""환전 시점 판단: 20거래일 안에 원화를 달러로 바꿔야 할 때, 시점을 고르면 더 많은 달러를 받는가?

매일을 '환전이 필요해진 날'로 보고 다음 방법을 비교 (받은 달러, '바로 전액'을 0 으로 한 bp 차이):
  바로 전액 / 20일 나눠서 / 20일선 아래로 내려오면 (못 내려오면 마지막 날) /
  1년 중 환율 상위 20% 면 나눠서, 아니면 바로 / 하루 0.5% 넘게 오른 날은 피하고 다음 날
또 1년 백분위별로 다음 20일 환율 변화를 본다 (높을 때 사면 손해인가).
"""
import json, os
import numpy as np
import pandas as pd

C = os.path.join(os.path.dirname(__file__), "cache")
r = json.load(open(os.path.join(C, "KRW_X.json")))
fx = pd.Series([x[1] for x in r], index=pd.to_datetime([x[0] for x in r], unit="s").normalize())
fx = fx[~fx.index.duplicated(keep="last")]
fx = fx[(fx > 700) & (fx < 2500)]                       # 야후 오표기 제거
v = fx.values
n, W = len(v), 20
ma20 = pd.Series(v).rolling(20).mean().values
pct = pd.Series(v).rolling(250).apply(lambda a: (a[:-1] < a[-1]).mean(), raw=True).values
res = {k: [] for k in ("20일 나눠서", "20일선 아래로 오면", "1년 상위 20%면 나눠서", "급등한 날 피하기")}
for i in range(260, n - W):
    now = 1 / v[i]                                       # 1원당 달러
    seg = v[i:i + W]
    res["20일 나눠서"].append(np.mean(1 / seg) / now - 1)
    j = next((k for k in range(W) if v[i + k] < ma20[i + k]), W - 1)
    res["20일선 아래로 오면"].append((1 / v[i + j]) / now - 1)
    res["1년 상위 20%면 나눠서"].append((np.mean(1 / seg) if pct[i] >= 0.8 else now) / now - 1)
    up = v[i] / v[i - 1] - 1 > 0.005
    res["급등한 날 피하기"].append(((1 / v[i + 1]) if up else now) / now - 1)
print(f"원달러 {fx.index[0].date()} ~ {fx.index[-1].date()} · 지금 {v[-1]:.1f}원 · 1년 백분위 {pct[-1]*100:.0f}%")
out = {"now": float(v[-1]), "pct1y": float(pct[-1])}
for k, a in res.items():
    a = np.array(a) * 1e4
    out[k] = {"mean_bp": float(a.mean()), "median_bp": float(np.median(a)), "p5": float(np.percentile(a, 5)), "p95": float(np.percentile(a, 95)), "better": float((a > 0).mean())}
    print(f"  {k:<16} 평균 {a.mean():+6.1f}bp · 중앙값 {np.median(a):+6.1f}bp · 나빴던 5% {np.percentile(a,5):+7.1f}bp · 좋았던 5% {np.percentile(a,95):+7.1f}bp · 바로 전액보다 나은 날 {(a>0).mean()*100:3.0f}%")
fwd = pd.Series(v).shift(-20).values / v - 1
d = pd.DataFrame({"pct": pct, "fwd": fwd}).dropna()
d["b"] = pd.cut(d.pct, [0, .2, .4, .6, .8, .9, 1.0001], right=False)
print("  1년 백분위별 다음 20일 환율 변화 (+면 기다린 쪽이 손해)")
out["by_pct"] = {}
for b, g in d.groupby("b", observed=True):
    print(f"    {str(b):<14} {len(g):5d}일 · 평균 {g.fwd.mean()*100:+.2f}% · 오른 비율 {(g.fwd>0).mean()*100:.0f}%")
    out["by_pct"][str(b)] = {"n": int(len(g)), "mean": float(g.fwd.mean()), "up": float((g.fwd > 0).mean())}
# 분할의 효과: 결과의 흩어짐(운) 줄이기
a = np.array(res["20일 나눠서"]) * 1e4
lump_vs_split_sd = float(np.std(np.r_[[(1 / v[i + W - 1]) * v[i] - 1 for i in range(260, n - W)]]) * 1e4)
print(f"  참고: 20일 동안 환율이 움직이는 폭(표준편차) {lump_vs_split_sd:.0f}bp, 나눠서 사면 결과 흩어짐 {a.std():.0f}bp")
json.dump(out, open(os.path.join(os.path.dirname(__file__), "fx_timing.json"), "w"), ensure_ascii=False, indent=1)
