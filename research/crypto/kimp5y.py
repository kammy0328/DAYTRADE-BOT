"""김프 전략 5년 검증 (2026-12-30): 정리 규칙, 테더만 사고팔기, 이더리움, 손절·보유 기간·김프 상한. 결과는 README.md."""
import json, numpy as np, bisect, time, itertools
L = lambda n: {int(k): v for k, v in json.load(open(f"raw5y/{n}.json")).items()}
up, ok, fxh, fxd, fund = L("up"), L("okx"), L("fxh"), L("fxd"), L("fund")
H = 3600; 
hk, dk = sorted(fxh), sorted(fxd); h0 = hk[0]
def fx_at(t):                                   # t 시작 1시간봉의 끝에 알 수 있는 환율
    if t >= h0 + H: return fxh[hk[bisect.bisect_right(hk, t) - 1]]
    i = bisect.bisect_right(dk, t + H - 24*H) - 1
    return fxd[dk[max(i, 0)]]
f8 = {round(t/H/8)*8*H: v for t, v in fund.items()}
CUT = 1783641600                                # 2026-07-10: 설정을 고를 때 본 기간의 시작
Y = lambda t: time.gmtime(t).tm_year
def zscore(k, w):
    n = len(k); c = np.cumsum(np.insert(k, 0, 0)); c2 = np.cumsum(np.insert(k*k, 0, 0)); z = np.full(n, np.nan); a = np.arange(w-1, n)
    m = (c[a+1]-c[a+1-w])/w; v = (c2[a+1]-c2[a+1-w])/w - m**2; z[a] = (k[a]-m)/np.sqrt(np.maximum(v, 1e-14)*w/(w-1)); return z
class Hedge:                                    # 업비트 현물 + 해외 선물 숏
    def __init__(s, up, ok, start=0, cost=0.0024):
        up, ok = L(up), L(ok); s.T = np.array([t for t in sorted(set(up) & set(ok)) if t >= start]); s.kr = np.array([up[t][3] for t in s.T]); s.us = np.array([ok[t][3] for t in s.T])
        s.fx = np.array([fx_at(t) for t in s.T]); s.k = s.kr/(s.us*s.fx) - 1; s.cost = cost
        s.fd = np.array([f8.get(t+H, 0.0) if (t+H) % (8*H) == 0 else 0.0 for t in s.T]); s.cf = np.cumsum(s.fd*s.us*s.fx)
    def pnl(s, e, j): return (s.kr[j]-s.kr[e])/s.kr[e] + (s.us[e]-s.us[j])*s.fx[j]/s.kr[e] + (s.cf[j]-s.cf[e])/s.kr[e] - s.cost
class Tether:                                   # 업비트 테더 현물만
    def __init__(s, start=0, cost=0.00174):
        u = L("usdt"); s.T = np.array([t for t in sorted(u) if t >= start]); s.p = np.array([u[t][3] for t in s.T]); s.fx = np.array([fx_at(t) for t in s.T]); s.k = s.p/s.fx - 1; s.cost = cost
    def pnl(s, e, j): return s.p[j]/s.p[e] - 1 - s.cost
def sim(m, w=168, zi=-2.0, zo=1.0, profit_only=False, maxd=30, lag=1, sig=None, kmax=None, stop=None):
    k = m.k if sig is None else sig; z = zscore(k, w); T = m.T; n = len(T); tr = []; i = w; mt = np.zeros(n); eq = 0.0
    while i < n-1-lag:
        mt[i] = eq
        if not (z[i] <= zi and (kmax is None or k[i] <= kmax)): i += 1; continue
        for q in range(i, min(i+lag+1, n)): mt[q] = eq
        e = i+lag; j = e+1
        while j < n-1:
            g = m.pnl(e, j); mt[j] = eq + g
            if (z[j-lag if lag else j] >= zo and j-lag > e and (g >= 0 or not profit_only)) or T[j]-T[e] >= maxd*86400 or (stop and g <= -stop): break
            j += 1
        g = m.pnl(e, j); eq += g; mt[j] = eq; tr.append((T[e], T[j], g, (T[j]-T[e])/86400, m.k[e], m.k[j])); i = j+1
    mt[i:] = eq
    return tr, mt
def rep(nm, r, div=1.0):
    tr, mt = r; x = np.array([t[2] for t in tr])/div; mt = mt/div; dd = (np.maximum.accumulate(mt)-mt).max(); by = {}
    for t in tr: by[Y(t[1])] = by.get(Y(t[1]), 0) + t[2]/div
    a = sum(t[2] for t in tr if t[0] < CUT)/div; h = sum(t[3] for t in tr)
    print(f"{nm:34} {len(tr):4}번 {x.sum()*100:+6.1f}% 안 본 {a*100:+6.1f}% 승률 {(x>0).mean():.0%} 낙폭 {dd*100:4.1f}% 최악 {x.min()*100:+.1f}% 중앙 {np.median(x)*100:+.2f}% 보유 {h/((r[1].size)/24):.0%} | " + " ".join(f"{y}:{v*100:+.1f}" for y, v in sorted(by.items())))
if __name__ == "__main__":
    S = 1717718400                              # 테더가 업비트에 올라온 2024-06-07
    B, E = Hedge("up", "okx", S), Hedge("up_eth", "okx_eth", S); U = Tether(S)
    print("== 테더 상장 뒤 (2024-06-07~), 모두 1시간 늦게 체결, 1회 금액 기준")
    rep("BTC 헤지 · 지금 규칙", sim(B, profit_only=True)); rep("BTC 헤지 · 손실이어도 정리", sim(B)); rep("ETH 헤지 · 손실이어도 정리", sim(E))
    rep("테더만 · 테더 김프 신호 · 지금 규칙", sim(U, profit_only=True)); rep("테더만 · 테더 김프 신호", sim(U))
    ib = {t: v for t, v in zip(B.T, B.k)}; sg = np.array([ib.get(t, np.nan) for t in U.T]); ok = ~np.isnan(sg); sg = np.interp(np.arange(len(sg)), np.flatnonzero(ok), sg[ok])
    rep("테더만 · BTC 김프 신호", sim(U, sig=sg))
    print("== 총자금 기준 (헤지는 1회 금액의 1.75배 필요, 테더는 1배)"); rep("BTC 헤지 · 손실이어도 정리", sim(B), 1.75); rep("테더만", sim(U))
    print("== 5년 (2022~)"); B5, E5 = Hedge("up", "okx"), Hedge("up_eth", "okx_eth"); rep("BTC 지금 규칙", sim(B5, profit_only=True)); rep("BTC 손실이어도", sim(B5)); rep("ETH 손실이어도", sim(E5))
    for hold in (10, 20): rep(f"BTC 손실이어도 · 최대 {hold}일", sim(B5, maxd=hold))
    for st in (0.015, 0.03): rep(f"BTC 손실이어도 · 손절 {st:.1%}", sim(B5, stop=st))
    for km in (0.0, 0.01, 0.02): rep(f"BTC 손실이어도 · 김프 {km:.0%} 이하만", sim(B5, kmax=km))
    print("== 설정 이웃 27가지: 안 본 기간 합계(1회 금액) 플러스 수 / 중앙 / 최소, 낙폭 중앙")
    for nm, m in (("BTC 헤지", B), ("테더", U)):
        r = [sim(m, a, b, c) for a, b, c in itertools.product((72, 168, 336), (-1.5, -2.0, -2.5), (0.0, 1.0, 1.5))]
        s = [sum(t[2] for t in q[0] if t[0] < CUT)*100 for q in r]; d = [(np.maximum.accumulate(q[1])-q[1]).max()*100 for q in r]
        print(f"  {nm}: {sum(v > 0 for v in s)}/27 · {np.median(s):+.1f}% · {min(s):+.1f}% · 낙폭 {np.median(d):.1f}% (최대 {max(d):.1f}%)")
    print("상관(하루 손익) BTC헤지-테더", round(np.corrcoef(np.diff(sim(B)[1][::24][:900]), np.diff(sim(U)[1][::24][:900]))[0, 1], 2) if len(B.T) == len(U.T) else (len(B.T), len(U.T)))
    print("그냥 테더를 들고 있었다면", f"{(U.p[-1]/U.p[0]-1)*100:+.1f}%", "환율", f"{(U.fx[-1]/U.fx[0]-1)*100:+.1f}%")
