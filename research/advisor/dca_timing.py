"""장기 모으기 시점 판단이 '매일 같은 금액'보다 나은가?

예산은 같게: 매 거래일 1만큼 돈이 들어오고, 규칙에 따라 그날 얼마를 살지 정한다. 안 쓴 돈은 연 3% 로 쌓인다.
마지막 자산 = 보유 평가액 + 남은 현금. '매일 같은 금액'(plain)과 비교한다. 가격만 쓴 값(배당 제외).
"""
import json, os
import numpy as np
import pandas as pd

C = os.path.join(os.path.dirname(__file__), "cache")


def load(n):
    r = json.load(open(os.path.join(C, n)))
    s = pd.Series([x[1] for x in r], index=pd.to_datetime([x[0] for x in r], unit="s").normalize())
    return s[~s.index.duplicated(keep="last")]


fx = load("KRW_X.json")
series = {
    "KOSPI": load("KS11.json"),
    "S&P500(원화)": (load("GSPC.json") * fx).dropna(),
    "금(원화)": (load("GC_F.json") * fx).dropna(),
}
vix = load("VIX.json")
CASH_D = 1.03 ** (1 / 250) - 1


def rule_mult(name, px, i, hi252, ma200, ret1, v):
    if name == "plain":
        return 1.0
    dd = 1 - px[i] / hi252[i]
    if name == "낙폭 클수록 더":
        return 0.7 if dd < .05 else 1.0 if dd < .10 else 1.5 if dd < .20 else 2.5 if dd < .30 else 4.0
    if name == "200일선 아래면 더":
        return 2.0 if px[i] < ma200[i] else 0.75
    if name == "200일선 위에서만":
        return 1e9 if px[i] >= ma200[i] else 0.0
    if name == "급락한 날 더":
        return 3.0 if ret1[i] <= -0.02 else 0.8
    if name == "VIX 높을 때 더":
        return np.nan if v is None or np.isnan(v[i]) else (2.5 if v[i] > 30 else 1.0 if v[i] > 20 else 0.7)
    raise ValueError(name)


def run(px, name, v=None):
    px = px.values
    hi252 = pd.Series(px).rolling(252, min_periods=20).max().values
    ma200 = pd.Series(px).rolling(200, min_periods=50).mean().values
    ret1 = np.r_[0, px[1:] / px[:-1] - 1]
    units = cash = 0.0
    for i in range(len(px)):
        cash = cash * (1 + CASH_D) + 1.0
        m = rule_mult(name, px, i, hi252, ma200, ret1, v)
        if np.isnan(m):
            m = 1.0
        spend = min(cash, m)
        units += spend / px[i] * (1 - 0.00015)
        cash -= spend
    return units * px[-1] + cash


RULES = ["plain", "낙폭 클수록 더", "200일선 아래면 더", "200일선 위에서만", "급락한 날 더", "VIX 높을 때 더"]
out = {}
for nm, s in series.items():
    s = s.dropna()
    v = vix.reindex(s.index).ffill().values if nm.startswith("S&P") else None
    # 전체 기간
    base = run(s, "plain")
    full = {r: run(s, r, v) / base - 1 for r in RULES[1:] if not (r.startswith("VIX") and v is None)}
    # 5년 구간 (분기마다 시작)
    wins = {r: [] for r in full}
    starts = list(range(0, len(s) - 1250, 63))
    for st in starts:
        w = s.iloc[st:st + 1250]
        vw = v[st:st + 1250] if v is not None else None
        b = run(w, "plain")
        for r in full:
            wins[r].append(run(w, r, vw) / b - 1)
    print(f"\n== {nm} ({s.index[0].date()} ~ {s.index[-1].date()}) · 5년 구간 {len(starts)}개")
    out[nm] = {}
    for r in full:
        a = np.array(wins[r])
        out[nm][r] = {"full": full[r], "win": float((a > 0).mean()), "median": float(np.median(a)), "worst": float(a.min()), "best": float(a.max())}
        print(f"  {r:<14} 전체 {full[r]*100:+6.2f}% · 5년 구간에서 이긴 비율 {(a>0).mean()*100:3.0f}% · 중앙값 {np.median(a)*100:+5.2f}% · 최악 {a.min()*100:+6.2f}% · 최고 {a.max()*100:+6.2f}%")
json.dump(out, open(os.path.join(os.path.dirname(__file__), "dca_timing.json"), "w"), ensure_ascii=False, indent=1)
