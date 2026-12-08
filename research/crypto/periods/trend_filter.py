"""장기 추세 필터(일봉 종가가 N일 평균 위일 때만 매수) 검증 — 해마다 · 코인마다 · N=100/200 모두에서 나아지나."""
import os
ROOT = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", ".."))
import sys, json, time as _t
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__))); sys.path.insert(0, ROOT)
from multi_period import load, DAY
from ensemble_regime import ensemble, wf_topk
from coin import strategies as S

def trend_map(t, o, h, l, c, n):
    days = S.daily_from_hourly(t, o, h, l, c)
    cl = [d[4] for d in days]
    up = {}
    for i in range(1, len(days)):
        w = cl[max(0, i - n):i]                     # 전날까지 n일
        up[days[i][0] // DAY] = (len(w) == n and cl[i - 1] > sum(w) / n) if len(w) == n else None
    return days, up

def build(lane, ser, n, short_rule):
    """n=0 이면 필터 없음. short_rule: 'all' | 'down' (선물 매도는 하락 추세에서만)."""
    t, o, h, l, c, r, fh = ser
    long_only = lane == "spot"
    cost = S.SPOT_COST if lane == "spot" else S.FUT_COST
    days, up = trend_map(t, o, h, l, c, n) if n else (S.daily_from_hourly(t, o, h, l, c), {})
    by = {}
    cache = {}
    for p in S.POS_GRID:
        key = (p["win_d"], p["q"])
        if key not in cache:
            sig = S.pos_signals(r, 24 * p["win_d"], p["q"])
            if n:
                sig = list(sig)
                for i, sd in enumerate(sig):
                    u = up.get(t[i] // DAY)
                    if sd > 0 and u is not True:
                        sig[i] = 0
                    elif sd < 0 and short_rule == "down" and u is not False:
                        sig[i] = 0
            cache[key] = sig
        by[("pos", json.dumps(p, sort_keys=True))] = S.hold_trades(t, o, h, l, cache[key], p["hold_h"], p["stop"], long_only, cost,
                                                                 fh if lane == "fut" else None)
    if lane == "spot":
        for p in S.VB_GRID:
            tr = S.vb_trades(days, p["k"], p["ma"], cost)
            if n:
                tr = [x for x in tr if up.get(x[0] // DAY) is True]
            by[("vb", json.dumps(p, sort_keys=True))] = tr
    return by

if __name__ == "__main__":
    Y = lambda s: int(_t.mktime(_t.strptime(s, "%Y-%m-%d")))
    for coin in ("BTC", "ETH"):
        ser = load(coin)
        now = ser[0][-1] + 3600
        periods = [(Y("2023-08-01"), Y("2024-01-01")), (Y("2024-01-01"), Y("2025-01-01")), (Y("2025-01-01"), Y("2026-01-01")), (Y("2026-01-01"), now)]
        for lane in ("spot", "fut"):
            variants = [("필터 없음", 0, "all"), ("100일선 매수만", 100, "all"), ("200일선 매수만", 200, "all")]
            if lane == "fut":
                variants += [("200일선 매수·매도", 200, "down")]
            bys = {name: build(lane, ser, n, sr) for name, n, sr in variants}
            for fam in (["pos", "vb"] if lane == "spot" else ["pos"]):
                print(f"\n== {coin} {lane} {fam}  [2023하반기 | 2024 | 2025 | 2026] 수익/낙폭")
                for name, *_ in variants:
                    by = bys[name]
                    keys = [k for k in by if k[0] == fam]
                    eq = [ensemble(by, keys, a, b) for a, b in periods]
                    t3 = [wf_topk(by, fam, a, b, 365 * DAY, 91 * DAY, 3) for a, b in periods[2:]]
                    t1 = [wf_topk(by, fam, a, b, 730 * DAY, 365 * DAY, 1) for a, b in periods[2:]]
                    fmt = lambda xs: " | ".join(f"{x[0]*100:+6.1f}% {x[1]*100:4.1f}%" for x in xs)
                    print(f"  {name:<14} 균등: {fmt(eq)}")
                    print(f"  {'':<14} 상위3(1y/3m) 25·26: {fmt(t3)}   1등(2y/1y) 25·26: {fmt(t1)}")
