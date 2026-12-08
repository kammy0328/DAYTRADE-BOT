"""운영 방식 비교 (지난 두 해 OOS): 설정을 매일 다시 고름(지금) vs 분기마다 vs 1년마다, 그리고 200일선 필터를 고를 수 있는 설정으로 추가."""
import os
ROOT = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", ".."))
import sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__))); sys.path.insert(0, ROOT)
from multi_period import load, DAY, wf
from trend_filter import build

if __name__ == "__main__":
    Y = 365 * DAY
    tot = {}
    for coin in ("BTC", "ETH"):
        ser = load(coin)
        now = ser[0][-1] + 3600
        yrs = [(now - 2 * Y, now - Y), (now - Y, now)]
        for lane in ("spot", "fut"):
            base = build(lane, ser, 0, "all")
            filt = build(lane, ser, 200, "all")
            ext = dict(base)
            ext.update({(k[0], k[1][:-1] + ', "tf": 200}'): v for k, v in filt.items()})
            for fam in (["pos", "vb"] if lane == "spot" else ["pos"]):
                print(f"\n== {coin} {lane} {fam}  (지난 두 해: 수익/낙폭)")
                for gname, by in (("지금 설정들", base), ("+200일선 선택지", ext)):
                    for step, sname in ((7, "매주"), (91, "분기"), (365, "1년")):
                        rs = [wf(by, fam, a, b, 2 * Y, step * DAY) for a, b in yrs]
                        k = (gname, sname); tot[k] = tot.get(k, 0.0) + sum(x[0] for x in rs)
                        tf_used = sum(1 for x in rs for p in x[3] if '"tf"' in p)
                        print(f"  {gname:<12} {sname:<4}: " + " | ".join(f"{x[0]*100:+6.1f}% {x[1]*100:4.1f}% ({x[2]}회)" for x in rs)
                              + (f"  필터 고른 횟수 {tf_used}/{sum(len(x[3]) for x in rs)}" if gname != "지금 설정들" else ""))
    print("\n합계(6개 조합 × 두 해 수익 단순합):")
    for k, v in tot.items():
        print(f"  {k[0]:<12} {k[1]:<4}: {v*100:+7.1f}%")
