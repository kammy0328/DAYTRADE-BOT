"""장기 모으기 계획 검토: 기간(1·3·5·10년) · 배당 포함(근사) · '모자란 종목부터 사기'(파는 것 없이 비율 맞추기)까지.
매 거래일 같은 금액, 원화 기준. 국내=KOSPI, 미국=S&P500×원달러, 금=금 선물×원달러 (ETF 대신 오래된 지수로)."""
import json, os
import numpy as np, pandas as pd
C = os.path.join(os.path.dirname(__file__), "cache")
def load(n):
    r = json.load(open(os.path.join(C, n)))
    s = pd.Series([x[1] for x in r], index=pd.to_datetime([x[0] for x in r], unit="s").normalize())
    return s[~s.index.duplicated(keep="last")]
fx = load("KRW_X.json"); fx = fx[(fx > 700) & (fx < 2500)]
df = pd.DataFrame({"국내": load("KS11.json"), "미국": load("GSPC.json") * fx, "금": load("GC_F.json") * fx}).dropna()
DIV = np.array([0.018, 0.016, 0.0])          # 연 배당 근사 (KOSPI·S&P500, 금은 없음)
days = np.diff(df.index.values).astype("timedelta64[D]").astype(float)
tr = df.values.copy()
grow = np.cumprod(np.vstack([np.ones(3), (1 + DIV[None, :]) ** (days[:, None] / 365)]), axis=0)
TR = tr * grow                                  # 배당을 다시 산 것으로 본 가격 (근사)

def run(w, px, mode="fixed"):
    w = np.array(w, float); units = np.zeros(3); inv = 0.0; rel_min = 0.0
    for i in range(len(px)):
        p = px[i]
        if mode == "fixed":
            units += w / p
        else:                                   # 모자란 종목부터: 오늘 돈 1을 목표 비율에서 가장 모자란 곳에
            val = units * p; tot = val.sum() + 1.0
            gap = w * tot - val
            gap[w == 0] = -np.inf
            j = int(np.argmax(gap)); units[j] += 1.0 / p[j]
        inv += 1
        rel = (units @ p) / inv - 1
        rel_min = min(rel_min, rel)
    return (units @ px[-1]) / inv - 1, rel_min

MIX = {"국내만": [1, 0, 0], "미국만": [0, 1, 0], "금만": [0, 0, 1], "국내·미국 반반": [.5, .5, 0],
       "국내 25·미국 50·금 25": [.25, .5, .25], "셋 똑같이 (지금)": [1/3, 1/3, 1/3]}
out = {}
print(f"{df.index[0].date()} ~ {df.index[-1].date()} · 시작점을 분기마다 옮겨 가며")
for label, px in (("가격만", tr), ("배당 포함(근사)", TR)):
    print(f"\n### {label}")
    for yrs in (1, 3, 5, 10):
        L = 250 * yrs
        starts = list(range(0, len(px) - L, 63))
        print(f"  [{yrs}년 모으기 · {len(starts)}구간]  중앙값 / 가장 나쁜 / 손실로 끝난 비율 / 도중 최대 하락(중앙값)")
        for k, m in MIX.items():
            for mode in (("fixed", "모자란 종목부터") if k.startswith("셋") or k.startswith("국내 25") else ("fixed",)):
                rs = np.array([run(m, px[s:s + L], mode) for s in starts])
                name = k + ("" if mode == "fixed" else " · 모자란 종목부터")
                out[f"{label}|{yrs}|{name}"] = [float(np.median(rs[:, 0])), float(rs[:, 0].min()), float((rs[:, 0] < 0).mean()), float(np.median(rs[:, 1]))]
                print(f"    {name:<26} {np.median(rs[:,0])*100:+7.1f}%  {rs[:,0].min()*100:+7.1f}%  {(rs[:,0]<0).mean()*100:4.0f}%  {np.median(rs[:,1])*100:+6.1f}%")
json.dump(out, open(os.path.join(os.path.dirname(__file__), "saver_review.json"), "w"), ensure_ascii=False, indent=0)
