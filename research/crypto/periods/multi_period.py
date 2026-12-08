"""코인 전략 기간별·국면별 검증: 학습 기간(6개월~3년) · 다시 고르는 주기(1·3·12개월) · 시장 국면별 성적 · 국면 필터."""
import os
ROOT = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", ".."))
import json, sys
sys.path.insert(0, ROOT)
from pathlib import Path
from coin.history import History
from coin import strategies as S

DATA = Path(os.environ.get("COIN_DATA", os.path.join(ROOT, "data")))   # 앱 data 폴더 (coin_hist_*.json)
DAY = 86400
Y = 365 * DAY

def load(coin):
    h = History(DATA, coin)
    return h.series()

def trades_all(lane, coin, ser):
    t, o, hh, l, c, r, fh = ser
    long_only = lane == "spot"
    cost = S.SPOT_COST if lane == "spot" else S.FUT_COST
    out = {}
    cache = {}
    for p in S.POS_GRID:
        key = (p["win_d"], p["q"])
        if key not in cache:
            cache[key] = S.pos_signals(r, 24 * p["win_d"], p["q"])
        out[("pos", json.dumps(p, sort_keys=True))] = S.hold_trades(t, o, hh, l, cache[key], p["hold_h"], p["stop"], long_only, cost,
                                                                  fh if lane == "fut" else None)
    if lane == "spot":
        days = S.daily_from_hourly(t, o, hh, l, c)
        for p in S.VB_GRID:
            out[("vb", json.dumps(p, sort_keys=True))] = S.vb_trades(days, p["k"], p["ma"], cost)
    return out

def comp(rs):
    eq = pk = 1.0; mdd = 0.0
    for r in rs:
        eq *= 1 + r; pk = max(pk, eq); mdd = max(mdd, 1 - eq / pk)
    return eq - 1, mdd

def wf(by, fam, start, end, train, step, metric="score"):
    """fam 안의 설정만, start~end 를 step 마다 직전 train 기간 성적으로 골라 이어 붙인 성적."""
    keys = [k for k in by if k[0] == fam]
    rs, picks = [], []
    a = start
    while a < end:
        b = min(a + step, end)
        lo = a - train if train else 0
        def sc(k):
            p = S.perf(by[k], lo, a)
            if metric == "score": return p.score
            return p.net
        best = max(keys, key=sc)
        picks.append(best[1])
        rs += [x[1] for x in by[best] if a <= x[0] < b]
        a = b
    net, mdd = comp(rs)
    return net, mdd, len(rs), picks

def year_split(by, fam, train, step, years):
    out = []
    for (a, b) in years:
        out.append(wf(by, fam, a, b, train, step))
    return out

if __name__ == "__main__":
    import time as _t
    res = {}
    for coin in ("BTC", "ETH"):
        ser = load(coin)
        t = ser[0]
        print(coin, "hours", len(t), "from", _t.strftime("%Y-%m-%d", _t.gmtime(t[0])), "to", _t.strftime("%Y-%m-%d", _t.gmtime(t[-1])))
        now = t[-1] + 3600
        # 평가 구간: 2025-01-01 ~ 지금 (두 해: 2025, 2026)
        y25 = int(_t.mktime(_t.strptime("2025-01-01", "%Y-%m-%d"))) - _t.timezone * 0
        y26 = int(_t.mktime(_t.strptime("2026-01-01", "%Y-%m-%d")))
        years = [(y25, y26), (y26, now)]
        for lane in ("spot", "fut"):
            by = trades_all(lane, coin, ser)
            fams = ["pos", "vb"] if lane == "spot" else ["pos"]
            for fam in fams:
                rows = []
                for train_d in (180, 365, 730):
                    for step_d in (30, 91, 365):
                        r25, r26 = year_split(by, fam, train_d * DAY, step_d * DAY, years)
                        rows.append((train_d, step_d, r25[0], r25[1], r25[2], r26[0], r26[1], r26[2]))
                # 확장형 (처음부터 지금까지 전부로 학습)
                for step_d in (30, 91, 365):
                    r25, r26 = year_split(by, fam, 0, step_d * DAY, years)
                    rows.append(("all", step_d, r25[0], r25[1], r25[2], r26[0], r26[1], r26[2]))
                print(f"\n== {coin} {lane} {fam}  (학습일, 재선택일: 2025 수익/낙폭/거래 | 2026 수익/낙폭/거래)")
                for r in rows:
                    print(f"  train {str(r[0]):>4} step {r[1]:>3}:  {r[2]*100:+7.1f}% {r[3]*100:5.1f}% {r[4]:3d} | {r[5]*100:+7.1f}% {r[6]*100:5.1f}% {r[7]:3d}")
                res[f"{coin}_{lane}_{fam}"] = rows
    json.dump(res, open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "multi_period.json"), "w"))
