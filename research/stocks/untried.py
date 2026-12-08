"""아직 안 써 본 주식 매매법 빠른 검증 (분봉 근사: 다음 봉 시가 진입, 봉 고저로 손절·목표 판정, 비용 포함)."""
import sys, itertools, numpy as np
from collections import defaultdict
from datetime import date
from ds2 import build
COST = {"KR": 0.0003 + 0.0020 + 0.0010, "US": 0.0020 + 0.0006}     # 수수료 왕복 + 거래세 + 호가·체결 손해
HM = {"KR": dict(open=(9, 0), eod_in=(14, 0), eod_out=(14, 55), last_in=(14, 20)), "US": dict(open=(9, 30), eod_in=(15, 0), eod_out=(15, 55), last_in=(15, 20))}
def days_of(ds, market):
    end = date(2026, 12, 4)
    return [d for d in ds.days() if d <= end]
def daybars(ds):
    out = defaultdict(dict)
    for s, bars in ds.bars.items():
        for b in bars:
            out[s].setdefault(b["t"].date(), []).append(b)
    return out
def feats(bars, hm):
    b = [x for x in bars if (x["t"].hour, x["t"].minute) >= hm["open"]]
    if len(b) < 30: return None
    o = np.array([x["o"] for x in b]); h = np.array([x["h"] for x in b]); l = np.array([x["l"] for x in b]); c = np.array([x["c"] for x in b]); v = np.array([x["v"] for x in b])
    tp = (h + l + c) / 3; cv = np.cumsum(v); vwap = np.where(cv > 0, np.cumsum(tp * v) / np.maximum(cv, 1e-9), c)
    d = np.diff(c, prepend=c[0]); up = np.convolve(np.clip(d, 0, None), np.ones(7) / 7)[:len(c)]; dn = np.convolve(np.clip(-d, 0, None), np.ones(7) / 7)[:len(c)]
    rsi = 100 - 100 / (1 + up / np.maximum(dn, 1e-12))
    hm_ = np.array([x["t"].hour * 60 + x["t"].minute for x in b])
    return o, h, l, c, v, vwap, rsi, hm_
def exit_sim(o, h, l, c, i, stop, target, tmax, end_i):
    px = o[i]
    for j in range(i, min(end_i, i + tmax) + 1):
        if l[j] <= px * (1 - stop): return -stop, j
        tg = target[j] if hasattr(target, "__len__") else px * (1 + target)
        if h[j] >= tg and tg > px: return tg / px - 1, j
    j = min(end_i, i + tmax)
    return c[j] / px - 1, j
def run(market):
    ds = build(market); db = daybars(ds); hm = HM[market]; days = days_of(ds, market); cost = COST[market]
    res = defaultdict(list)
    last_in = hm["last_in"][0] * 60 + hm["last_in"][1]; eod_in = hm["eod_in"][0] * 60 + hm["eod_in"][1]; eod_out = hm["eod_out"][0] * 60 + hm["eod_out"][1]
    for day in days:
        eod_c = []
        for s in ds.universe.get(day, []):
            bars = db.get(s, {}).get(day); pc = ds.prev_close.get((s, day))
            if not bars or not pc: continue
            f = feats(bars, hm)
            if f is None: continue
            o, h, l, c, v, vwap, rsi, m = f; n = len(c); end_i = max(np.flatnonzero(m <= eod_out)) if (m <= eod_out).any() else n - 1
            # S1 과매도 반등: VWAP 보다 x% 아래 + RSI<20 + 전일 대비 상승 중인 종목 → VWAP 복귀 노림
            for x, stp, tmax in itertools.product((0.015, 0.025), (0.010, 0.015), (30, 60)):
                for i in range(15, n - 2):
                    if m[i] > last_in: break
                    if c[i] <= vwap[i] * (1 - x) and rsi[i] < 20 and c[i] > pc:
                        r, j = exit_sim(o, h, l, c, i + 1, stp, vwap, tmax, end_i)
                        res[("S1 과매도 반등", x, stp, tmax)].append((day, r - cost)); break
            # S3 갭 하락 되돌림: 시가가 전일 종가보다 2% 이상 낮고 첫 5분이 양봉 → 60분 보유
            gap = o[0] / pc - 1
            if gap <= -0.02 and n > 70 and c[4] > o[0]:
                for stp in (0.010, 0.015):
                    r, j = exit_sim(o, h, l, c, 5, stp, 0.5 * abs(gap), 60, end_i)
                    res[("S3 갭 하락 되돌림", 0.02, stp, 60)].append((day, r - cost))
            # S2 마감 모멘텀 후보: eod_in 시각에 당일 +3% 이상, VWAP 위, 고가의 1% 이내
            idx = np.flatnonzero(m >= eod_in)
            if len(idx) and idx[0] + 1 < end_i:
                i = idx[0]; chg = c[i] / pc - 1
                if chg >= 0.03 and c[i] > vwap[i] and c[i] >= h[:i + 1].max() * 0.99:
                    eod_c.append((chg, o, h, l, c, i, end_i))
        for top in (2, 4):
            for stp in (0.010, 0.020):
                for chg, o, h, l, c, i, end_i in sorted(eod_c, key=lambda z: -z[0])[:top]:
                    r, j = exit_sim(o, h, l, c, i + 1, stp, 9.9, 10_000, end_i)
                    res[("S2 마감 모멘텀", top, stp, 0)].append((day, r - cost))
    half = days[len(days) // 2]
    print(f"\n== {market} ({len(days)}거래일, 왕복 비용 {cost*100:.2f}%) — 종목당 40% 비중으로 환산한 합계")
    print(f"{'매매법':<14}{'조건':<20}{'거래':>5}{'승률':>6}{'1회 평균':>9}{'합계':>8}{'앞':>7}{'뒤':>7}")
    for k, t in sorted(res.items()):
        r = np.array([x[1] for x in t]); a = sum(x[1] for x in t if x[0] < half); b = sum(x[1] for x in t if x[0] >= half)
        print(f"{k[0]:<14}{str(k[1:]):<20}{len(r):>5}{(r>0).mean()*100:>5.0f}%{r.mean()*1e4:>8.1f}bp{r.sum()*40:>+7.2f}%{a*40:>+7.2f}{b*40:>+7.2f}")
for mk in sys.argv[1:]: run(mk)
