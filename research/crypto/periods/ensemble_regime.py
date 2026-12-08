"""설정 하나를 고르는 대신 여러 설정을 나눠 돌리면(앙상블) 기간이 달라도 덜 흔들리나 · 시장 국면별 성적."""
import os
ROOT = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", ".."))
import sys, time as _t
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__))); sys.path.insert(0, ROOT)
from multi_period import load, trades_all, comp, DAY
from coin import strategies as S

def daily_returns(trades, a, b):
    """거래 목록 → 진입일 기준 일 수익 (같은 날 여러 거래는 합)."""
    d = {}
    for ts, r, *_ in trades:
        if a <= ts < b:
            k = ts // DAY
            d[k] = d.get(k, 0.0) + r
    return d

def ensemble(by, keys, a, b):
    """설정마다 같은 몫(1/n)을 넣었다고 보고 일별 합산 → 복리."""
    n = len(keys)
    tot = {}
    for k in keys:
        for day, r in daily_returns(by[k], a, b).items():
            tot[day] = tot.get(day, 0.0) + r / n
    rs = [tot[d] for d in sorted(tot)]
    net, mdd = comp(rs)
    return net, mdd, len(rs)

def wf_topk(by, fam, start, end, train, step, k):
    keys_all = [x for x in by if x[0] == fam]
    tot = {}
    a = start
    while a < end:
        b = min(a + step, end)
        lo = a - train if train else 0
        ranked = sorted(keys_all, key=lambda x: S.perf(by[x], lo, a).score, reverse=True)[:k]
        for kk in ranked:
            for day, r in daily_returns(by[kk], a, b).items():
                tot[day] = tot.get(day, 0.0) + r / len(ranked)
        a = b
    rs = [tot[d] for d in sorted(tot)]
    return comp(rs) + (len(rs),)

if __name__ == "__main__":
    for coin in ("BTC", "ETH"):
        ser = load(coin)
        t, o, h, l, c = ser[:5]
        now = t[-1] + 3600
        y25 = int(_t.mktime(_t.strptime("2025-01-01", "%Y-%m-%d"))); y26 = int(_t.mktime(_t.strptime("2026-01-01", "%Y-%m-%d")))
        y24 = int(_t.mktime(_t.strptime("2024-01-01", "%Y-%m-%d")))
        for lane in ("spot", "fut"):
            by = trades_all(lane, coin, ser)
            for fam in (["pos", "vb"] if lane == "spot" else ["pos"]):
                keys = [x for x in by if x[0] == fam]
                print(f"\n== {coin} {lane} {fam}: 2024 | 2025 | 2026 (수익/낙폭)")
                def row(name, f):
                    out = [f(a, b) for a, b in ((y24, y25), (y25, y26), (y26, now))]
                    print(f"  {name:<26}" + " | ".join(f"{x[0]*100:+7.1f}% {x[1]*100:4.1f}%" for x in out))
                row("모든 설정 균등 (선택 없음)", lambda a, b: ensemble(by, keys, a, b))
                row("상위3 · 2년 학습 · 1년마다", lambda a, b: wf_topk(by, fam, a, b, 730 * DAY, 365 * DAY, 3))
                row("상위3 · 1년 학습 · 3개월마다", lambda a, b: wf_topk(by, fam, a, b, 365 * DAY, 91 * DAY, 3))
                row("1등 · 2년 학습 · 1년마다", lambda a, b: wf_topk(by, fam, a, b, 730 * DAY, 365 * DAY, 1))
                row("1등 · 1년 학습 · 1년마다", lambda a, b: wf_topk(by, fam, a, b, 365 * DAY, 365 * DAY, 1))
