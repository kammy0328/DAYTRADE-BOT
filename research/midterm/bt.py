"""중~장기 투자 후보 검증: 일봉 수정 종가, 신호는 그날 종가로 정하고 '다음 날 종가'에 거래(보수적, 하루 늦게)."""
import json, pathlib, itertools, numpy as np, pandas as pd
from fetch import get
pd.set_option("display.width", 250); pd.set_option("display.max_columns", 30)

def series(sym, fx=False):
    d = get(sym); idx = pd.to_datetime(np.array(d["t"]) + d["off"], unit="s").normalize()
    s = pd.Series(d["a"] or d["c"], index=idx, dtype=float).dropna()
    s = s[~s.index.duplicated(keep="last")]
    return s

def panel(syms, start=None, krw=()):
    fx = series("KRW=X") if krw else None
    cols = {}
    for s in syms:
        x = series(s)
        if s in krw:
            x = (x * fx.reindex(x.index).ffill()).dropna()
        cols[s] = x
    p = pd.DataFrame(cols).sort_index().ffill()
    if start: p = p[p.index >= start]
    return p.dropna()

def stats(r, name=""):
    r = r.dropna(); eq = (1 + r).cumprod(); yrs = len(r) / 252
    cagr = eq.iloc[-1] ** (1 / yrs) - 1; vol = r.std() * np.sqrt(252)
    mdd = (eq / eq.cummax() - 1).min(); sh = cagr / vol if vol else 0
    roll = eq.pct_change(252).dropna()
    return {"name": name, "CAGR%": round(cagr * 100, 2), "vol%": round(vol * 100, 1), "MDD%": round(mdd * 100, 1),
            "sharpe": round(sh, 2), "calmar": round(cagr / -mdd if mdd else 0, 2), "worst1y%": round(roll.min() * 100, 1),
            "yrs": round(yrs, 1)}

def run(px, w, cost, lag=1):
    """w: 그날 종가로 정한 목표 비중 (행 합 ≤ 1, 나머지는 현금 0%). lag=1: 그 종가에 거래, 2: 다음 날 종가."""
    r = px.pct_change().fillna(0)
    pos = w.shift(lag).fillna(0)
    turn = pos.diff().abs().sum(axis=1).fillna(0)
    return (pos * r).sum(axis=1) - turn * cost

def month_ends(idx):
    s = pd.Series(idx, index=idx)
    return set(s.groupby([idx.year, idx.month]).last())

def week_ends(idx):
    s = pd.Series(idx, index=idx)
    return set(s.groupby([idx.isocalendar().year, idx.isocalendar().week]).last())

def hold_between(w_reb, idx):
    """리밸런스 날의 비중을 다음 리밸런스까지 유지."""
    return w_reb.reindex(idx).ffill().fillna(0)

def strat_bh(px, assets, freq="M"):
    ends = month_ends(px.index)
    w = pd.DataFrame(0.0, index=px.index, columns=px.columns)
    for a in assets: w[a] = 1 / len(assets)
    return w.loc[[d for d in px.index if d in ends]]

def strat_trend(px, assets, cash, L=200, freq="M"):
    """자산마다 1/N, 종가가 L일 평균 위일 때만 (아니면 그 몫은 현금 자산)."""
    ends = month_ends(px.index) if freq == "M" else week_ends(px.index)
    ma = px.rolling(L).mean()
    rows = []
    for d in px.index:
        if d not in ends or pd.isna(ma.loc[d, assets]).any(): continue
        w = pd.Series(0.0, index=px.columns)
        for a in assets:
            if px.loc[d, a] > ma.loc[d, a]: w[a] += 1 / len(assets)
            elif cash: w[cash] += 1 / len(assets)
        rows.append(w.rename(d))
    return pd.DataFrame(rows)

def mom(px, lbs):
    return sum(px / px.shift(l) - 1 for l in lbs) / len(lbs)

def strat_rot(px, assets, cash, K=3, lbs=(63, 126, 252), freq="M", absf="cash", ma=200, inv_vol=False):
    """상대 모멘텀 상위 K개 (1/K). absf: 'cash' = 현금보다 못하면 그 몫 현금, 'ma' = ma일 평균 아래면 현금, 'none'."""
    ends = month_ends(px.index) if freq == "M" else week_ends(px.index)
    m = mom(px, lbs); sma = px.rolling(ma).mean(); vol = px.pct_change().rolling(63).std()
    rows = []
    for d in px.index:
        if d not in ends: continue
        mm = m.loc[d, assets].dropna()
        if len(mm) < len(assets) or pd.isna(sma.loc[d, assets]).any(): continue
        top = mm.sort_values(ascending=False).index[:K]
        w = pd.Series(0.0, index=px.columns)
        ws = (1 / vol.loc[d, top]) if inv_vol else pd.Series(1.0, index=top)
        ws = ws / ws.sum()
        for a in top:
            ok = True
            if absf == "cash" and cash: ok = mm[a] > m.loc[d, cash]
            elif absf == "cash": ok = mm[a] > 0
            elif absf == "ma": ok = px.loc[d, a] > sma.loc[d, a]
            if ok: w[a] += ws[a]
            elif cash: w[cash] += ws[a]
        rows.append(w.rename(d))
    return pd.DataFrame(rows)

def rsi(s, n=2):
    d = s.diff(); up = d.clip(lower=0).ewm(alpha=1 / n).mean(); dn = (-d.clip(upper=0)).ewm(alpha=1 / n).mean()
    return 100 - 100 / (1 + up / dn)

def strat_rsi2(px, a, buy=10, ma=200, exit_ma=5, maxhold=10):
    """200일선 위에서 RSI(2) < buy 면 사고, 종가가 5일 평균 위면 판다 (최대 maxhold 일)."""
    s = px[a]; r2 = rsi(s); m = s.rolling(ma).mean(); m5 = s.rolling(exit_ma).mean()
    w = pd.Series(0.0, index=px.index); pos = 0; held = 0
    for i, d in enumerate(px.index):
        if pos:
            held += 1
            if s.iloc[i] > m5.iloc[i] or held >= maxhold: pos = 0
        elif s.iloc[i] > m.iloc[i] and r2.iloc[i] < buy:
            pos = 1; held = 0
        w.iloc[i] = pos
    return pd.DataFrame({a: w}).reindex(columns=px.columns, fill_value=0.0)
