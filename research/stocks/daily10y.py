"""단타가 아닌 방식의 10년 일봉 검증 (2026-12-30). 결과는 README.md 의 같은 제목.

시세는 daily_KR.pkl · daily_US.pkl 로 받아 둔 야후 일봉 {종목: [(날짜, 시, 고, 저, 종, 거래량)]}.
실행: python daily10y.py  (갭별 장중 수익)
"""
import pickle, numpy as np, sys, warnings
warnings.filterwarnings("ignore")
class P:
    def __init__(s, mk):
        d = pickle.load(open(f"daily_{mk}.pkl", "rb")); s.mk = mk
        cnt = {}
        for v in d.values():
            for r in v: cnt[r[0]] = cnt.get(r[0], 0) + 1
        th = max(cnt.values())*0.12; s.days = sorted(k for k, c in cnt.items() if c > th); ix = {k: i for i, k in enumerate(s.days)}; s.syms = sorted(d); n, m = len(s.days), len(s.syms)
        A = np.full((5, n, m), np.nan)
        for j, k in enumerate(s.syms):
            for r in d[k]:
                i = ix.get(r[0])
                if i is not None: A[:, i, j] = r[1:]
        s.O, s.H, s.L, s.C, s.V = A
        z = ~(s.V > 0); s.O[z] = s.H[z] = s.L[z] = np.nan; s.Cr = s.C.copy(); s.Cr[z] = np.nan
        s.amt = s.C*s.V; s.pc = np.vstack([np.full(m, np.nan), s.C[:-1]]); s.ret = s.Cr/s.pc - 1
        lim = 0.31 if mk == "KR" else 1.0
        s.bad = (np.abs(s.ret) > lim) | (np.abs(s.O/s.pc-1) > lim)                 # 액면분할·자료 오류로 보이는 날
        c = np.nan_to_num(s.amt); cs = np.cumsum(c, 0); a20 = np.full_like(c, np.nan); a20[20:] = (cs[20:]-cs[:-20])/20
        s.a20 = a20; s.a20p = np.vstack([np.full(m, np.nan), a20[:-1]])            # 어제까지 20일 평균 거래대금
        s.rank = (-np.nan_to_num(s.a20p)).argsort(1).argsort(1)
        s.yr = np.array([x[:4] for x in s.days])
        s.idx = np.nancumsum(np.where(True, np.nanmean(np.where((s.rank < 200) & ~s.bad, s.ret, np.nan), 1), 0))
    def fut(s, X, k): return np.vstack([X[k:], np.full((k, X.shape[1]), np.nan)])
def ma(C, n):
    c = np.nancumsum(np.nan_to_num(C), 0); o = np.full_like(C, np.nan); o[n:] = (c[n:]-c[:-n])/n; o[np.isnan(C)] = np.nan; return o
def ev(p, name, sig, score, R, k, cost, hold=1, start=130):
    """sig: 들어갈 조건, score 큰 순 k 개, R: 그 거래의 비용 전 수익률. 하루 수익 = 그날 산 것 평균 / 보유일."""
    n = len(p.days); day = np.zeros(n); cnt = 0; w = 0; rs = []
    for i in range(start, n):
        ok = sig[i] & ~np.isnan(R[i])
        j = np.flatnonzero(ok)
        if not len(j): continue
        j = j[np.argsort(-score[i, j])[:k]]; r = R[i, j]; rs.append(r); day[i] = (r.mean()-cost)*len(j)/k/hold; cnt += len(j); w += (r > cost).sum()
    if not rs: print(name, "없음"); return
    a = np.concatenate(rs); act = day[day != 0]; g = np.array([x.mean() for x in rs]); t = (g-cost).mean()/((g-cost).std()/np.sqrt(len(g)))
    y = {q: day[p.yr == q].sum() for q in sorted(set(p.yr))}; eq = np.cumsum(day); dd = (np.maximum.accumulate(eq)-eq).max(); half = p.days[n//2]
    print(f"{name:40} {cnt:6}건 승률 {w/cnt:.0%} 거래당 비용 전 {a.mean()*100:+.3f}% 후 {(a.mean()-cost)*100:+.3f}% (중앙 {np.median(a)*100:+.2f}) t {t:+.1f} | 연평균 {day.sum()/(n-start)*245*100:+.1f}% 낙폭 {dd*100:.0f}% | " + " ".join(f"{q[2:]}:{v*100:+.0f}" for q, v in y.items() if v))
    return day

import itertools
def prep(mk):
    p = P(mk); p.no = p.fut(p.O, 1); nb = p.fut(p.bad.astype(float), 1) > 0; p.on = np.where(nb, np.nan, p.no/p.C-1); p.rng = (p.C-p.L)/(p.H-p.L); p.ad = np.nan_to_num(p.amt)
    p.up = np.array([False]*150 + [p.idx[i] > p.idx[i-150:i].mean() for i in range(150, len(p.idx))])[:, None]; return p
def day(p, sig, score, R, k, cost, hold=1, start=130):
    n = len(p.days); d = np.zeros(n); c = 0; g = []
    for i in range(start, n):
        j = np.flatnonzero(sig[i] & ~np.isnan(R[i]))
        if len(j): j = j[np.argsort(-score[i, j])[:k]]; r = R[i, j]; d[i] = (r.mean()-cost)*len(j)/k/hold; c += len(j); g.append(r.mean()-cost)
    g = np.array(g); eq = np.cumsum(d); h = n//2; yr = (n-start)/245
    return dict(n=c, ann=d.sum()/yr*100, a=d[:h].sum()/((h-start)/245)*100, b=d[h:].sum()/((n-h)/245)*100, dd=(np.maximum.accumulate(eq)-eq).max()*100, t=g.mean()/g.std()*len(g)**.5, per=g.mean()*100, y={q: round(d[p.yr == q].sum()*100) for q in sorted(set(p.yr))})
def pr(nm, r): print(f"{nm:46} {r['n']:6}건 거래당 {r['per']:+.2f}% t {r['t']:+.1f} 연 {r['ann']:+6.1f}% (앞 {r['a']:+.1f} 뒤 {r['b']:+.1f}) 낙폭 {r['dd']:.0f}% {' '.join(f'{k[2:]}:{v:+d}' for k, v in r['y'].items())}")
if __name__ == "__main__":
    for mk, c in (("KR", .0035), ("US", .0025)):
        p = prep(mk); gap = p.O/p.pc-1; oc = np.where(p.bad, np.nan, p.C/p.O-1); ok = (p.rank < 300) & ~p.bad & (p.C > (1000 if mk == "KR" else 3)); h = len(p.days)//2
        print("==", mk, "거래대금 상위 300종목, 시가에 사서 종가에 팔았다면 (비용 전 / 비용", f"{c:.2%} 뒤)")
        for lo, hi in ((-.3, -.05), (-.05, -.02), (-.02, 0), (0, .01), (.01, .02), (.02, .03), (.03, .05), (.05, .1), (.1, .3)):
            s = ok & (gap > lo) & (gap <= hi); x = np.where(s, oc, np.nan); d = np.nanmean(x, 1); d = d[~np.isnan(d)]; a, b = np.nanmean(x[:h]), np.nanmean(x[h:]); yr = [np.nanmean(x[p.yr == y]) for y in sorted(set(p.yr))[1:]]
            print(f"  갭 {lo:+.0%}~{hi:+.0%}: {int(np.isfinite(x).sum()):7}건 {np.nanmean(x)*100:+.2f}% (앞 {a*100:+.2f} 뒤 {b*100:+.2f}) t {d.mean()/d.std()*len(d)**.5:+.1f} · 마이너스인 해 {sum(v < 0 for v in yr)}/{len(yr)}")
        on = np.where(ok, p.O/p.pc-1, np.nan); print("  비교: 같은 종목 전날 종가→시가", f"{np.nanmean(on)*100:+.3f}%", "시가→종가", f"{np.nanmean(np.where(ok, oc, np.nan))*100:+.3f}%")
