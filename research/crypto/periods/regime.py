"""시장 국면별 성적: 추세(200일선 위/아래) · 변동성(30일, 1년 중앙값 위/아래) · 펀딩비(최근 7일 평균 +/-) × 매수/매도."""
import os
ROOT = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", ".."))
import sys, statistics
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__))); sys.path.insert(0, ROOT)
from multi_period import load, trades_all, DAY
from coin import strategies as S

def features(ser):
    t, o, h, l, c, r, fh = ser
    days = S.daily_from_hourly(t, o, h, l, c)       # (ts, o, h, l, c)
    dts = [d[0] for d in days]; cl = [d[4] for d in days]
    feat = {}
    rets = [0.0] + [cl[i] / cl[i - 1] - 1 for i in range(1, len(cl))]
    for i in range(len(days)):
        ma200 = sum(cl[max(0, i - 199):i + 1]) / len(cl[max(0, i - 199):i + 1])
        vol30 = statistics.pstdev(rets[max(1, i - 29):i + 1]) if i > 5 else None
        feat[dts[i] // DAY] = {"trend": "상승" if cl[i] > ma200 else "하락", "vol30": vol30}
    # 변동성 높음/낮음: 직전 1년 중앙값 기준
    keys = sorted(feat)
    for j, k in enumerate(keys):
        hist = [feat[x]["vol30"] for x in keys[max(0, j - 365):j] if feat[x]["vol30"] is not None]
        v = feat[k]["vol30"]
        feat[k]["vol"] = "높음" if v is not None and hist and v > statistics.median(hist) else "낮음"
    # 펀딩비 7일 평균
    fd = {}
    for ts, f in zip(t, fh):
        fd.setdefault(ts // DAY, []).append(f)
    for k in keys:
        w = [x for d in range(k - 7, k) for x in fd.get(d, [])]
        feat[k]["fund"] = "+" if w and sum(w) / len(w) > 0 else "-"
    return feat

if __name__ == "__main__":
    out = {}
    for coin in ("BTC", "ETH"):
        ser = load(coin)
        feat = features(ser)
        for lane in ("spot", "fut"):
            by = trades_all(lane, coin, ser)
            for fam in (["pos", "vb"] if lane == "spot" else ["pos"]):
                pool = [x for k, v in by.items() if k[0] == fam for x in v]
                groups = {}
                for ts, r, why, side in pool:
                    f = feat.get(ts // DAY - 1)                   # 전날 기준 (그날 값을 쓰면 미래를 보는 셈)
                    if not f:
                        continue
                    for g in (f"추세 {f['trend']}", f"변동성 {f['vol']}", f"펀딩 {f['fund']}"):
                        key = (("매수" if side > 0 else "매도"), g)
                        groups.setdefault(key, []).append(r)
                print(f"\n== {coin} {lane} {fam} (모든 설정 거래를 합쳐서, 거래당 평균 · 승률 · 거래 수)")
                for (sd, g), rs in sorted(groups.items()):
                    if len(rs) < 30:
                        continue
                    print(f"  {sd} {g:<10} 평균 {statistics.mean(rs) * 100:+6.2f}%  승률 {sum(1 for x in rs if x > 0) / len(rs) * 100:4.0f}%  {len(rs):5d}회")
