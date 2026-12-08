"""장기 모으기 종목 구성: 한 종목만 vs 나눠서 (매 거래일 같은 금액, 2004~2026, 원화 기준, 가격만)."""
import json, os
import numpy as np, pandas as pd
C = os.path.join(os.path.dirname(__file__), "cache")
def load(n):
    r = json.load(open(os.path.join(C, n)))
    s = pd.Series([x[1] for x in r], index=pd.to_datetime([x[0] for x in r], unit="s").normalize())
    return s[~s.index.duplicated(keep="last")]
fx = load("KRW_X.json"); fx = fx[(fx > 700) & (fx < 2500)]
df = pd.DataFrame({"국내": load("KS11.json"), "미국": load("GSPC.json") * fx, "금": load("GC_F.json") * fx}).dropna()
def dca(w, px):
    units = np.zeros(px.shape[1]); inv = 0.0; vals = []; invs = []
    for i in range(len(px)):
        units += np.array(w) / px[i]; inv += 1
        vals.append(units @ px[i]); invs.append(inv)
    v, iv = np.array(vals), np.array(invs)
    rel = v / iv - 1
    return v[-1] / iv[-1] - 1, rel.min(), (rel < 0).mean()
MIX = {"국내만": [1, 0, 0], "미국만": [0, 1, 0], "금만": [0, 0, 1], "국내·미국 반반": [.5, .5, 0],
       "국내 40·미국 40·금 20": [.4, .4, .2], "셋 똑같이": [1/3, 1/3, 1/3]}
px = df.values
print(f"{df.index[0].date()} ~ {df.index[-1].date()}")
out = {}
rows = {k: [] for k in MIX}
for st in range(0, len(px) - 1250, 63):                 # 5년 구간
    w = px[st:st + 1250]
    for k, m in MIX.items():
        rows[k].append(dca(m, w))
for k, m in MIX.items():
    full = dca(m, px)
    a = np.array(rows[k])
    out[k] = {"full": full[0], "worst_full": full[1], "w5_median": float(np.median(a[:, 0])), "w5_worst": float(a[:, 0].min()),
              "w5_loss_share": float((a[:, 0] < 0).mean()), "w5_worst_dd": float(np.median(a[:, 1]))}
    print(f"  {k:<16} 전체 {full[0]*100:+7.0f}% · 5년 구간 중앙값 {np.median(a[:,0])*100:+5.1f}% · 가장 나쁜 5년 {a[:,0].min()*100:+6.1f}% · "
          f"5년 뒤 손실이던 구간 {(a[:,0]<0).mean()*100:3.0f}% · 도중 최대 원금 대비 하락(중앙값) {np.median(a[:,1])*100:+5.1f}%")
json.dump(out, open(os.path.join(os.path.dirname(__file__), "mix.json"), "w"), ensure_ascii=False, indent=1)
