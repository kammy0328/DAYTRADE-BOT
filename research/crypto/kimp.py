"""김프 헤지 전략: 업비트 현물 매수 + 바이낸스 선물 매도(같은 수량). 김프가 낮을 때 들어가 높을 때 정리.
가격 방향과 무관하게 김프 변화 + 펀딩비가 손익. 송금은 하지 않는다 (양쪽에 자금을 미리 둠)."""
import json, numpy as np, pandas as pd, itertools, sys
UP_FEE, BN_FEE, SLIP = 0.0005, 0.0005, 0.0002          # 업비트 0.05%, 바이낸스 taker 0.05%, 호가 차이
def series():
    up = pd.DataFrame(json.load(open("raw/up_KRW-BTC.json")), columns=["t", "o", "h", "l", "c", "v"]).set_index("t")
    us = pd.DataFrame(json.load(open("raw/up_KRW-USDT.json")), columns=["t", "o", "h", "l", "c", "v"]).set_index("t")
    bn = pd.DataFrame(json.load(open("raw/bn_BTCUSDT.json")), columns=["t", "o", "h", "l", "c", "v", "tb"]).set_index("t")
    fx = json.load(open("raw/fx.json"))["chart"]["result"][0]
    fxs = pd.Series(fx["indicators"]["quote"][0]["close"], index=fx["timestamp"]).dropna()
    df = pd.DataFrame({"kr": up.c, "us": bn.c}).dropna()
    df["usdt"] = us.c.reindex(df.index).ffill()
    df["fx"] = fxs.reindex(df.index.union(fxs.index)).sort_index().ffill().reindex(df.index)
    df = df.dropna()
    df["k"] = df.kr / (df.us * df.fx) - 1            # 김프 (은행 환율 기준)
    df["ku"] = df.usdt / df.fx - 1                   # 테더 김프
    fr = pd.Series(dict(json.load(open("raw/fr_BTCUSDT.json"))))
    df["fund"] = fr.reindex(df.index).fillna(0.0)    # 8시간마다 한 번 (숏은 + 일 때 받음)
    df.index = pd.to_datetime(df.index, unit="s")
    return df
def run(df, win_h, z_in, z_out, min_gain, max_hold_d=30):
    k = df.k.rolling(5).mean()                        # 5분 평균으로 순간 튐 제거
    m = k.rolling(win_h * 60).mean(); s = k.rolling(win_h * 60).std()
    z = ((k - m) / s).values; kv = df.k.values; kr = df.kr.values; us = df.us.values; fx = df.fx.values; fund = df.fund.values
    cost = 2 * (UP_FEE + BN_FEE) + 2 * SLIP
    tr = []; i = win_h * 60; n = len(df)
    while i < n - 1:
        if not (z[i] <= z_in): i += 1; continue
        e = i; f = 0.0; worst = 0.0
        j = i + 1
        while j < n - 1:
            f += fund[j]
            g = (kr[j] - kr[e]) / kr[e] + (us[e] - us[j]) * fx[j] / kr[e]      # 원화 기준 손익률 (업비트 매수금액 대비)
            worst = min(worst, g)
            if (z[j] >= z_out and g + f - cost >= min_gain) or (j - e) >= max_hold_d * 1440: break
            j += 1
        g = (kr[j] - kr[e]) / kr[e] + (us[e] - us[j]) * fx[j] / kr[e]
        tr.append((df.index[e], df.index[j], kv[e], kv[j], g, f, g + f - cost, worst, (j - e) / 1440))
        i = j + 1
    return pd.DataFrame(tr, columns=["in", "out", "k_in", "k_out", "spread", "fund", "net", "worst", "days"])
if __name__ == "__main__":
    df = series()
    print("기간", df.index[0], "~", df.index[-1], len(df))
    d = df.k.resample("1D").agg(["min", "max", "mean"]) * 100
    print("김프 %%: 평균 %.2f  최저 %.2f  최고 %.2f  일중 변동폭 평균 %.2f  표준편차 %.2f" % (df.k.mean() * 100, df.k.min() * 100, df.k.max() * 100, (d["max"] - d["min"]).mean(), df.k.std() * 100))
    print("테더 김프 %%: 평균 %.2f 최저 %.2f 최고 %.2f | BTC김프-테더김프 차이 표준편차 %.3f" % (df.ku.mean() * 100, df.ku.min() * 100, df.ku.max() * 100, (df.k - df.ku).std() * 100))
    print("월별 김프 평균:", (df.k.resample("ME").mean() * 100).round(2).to_dict())
    print("펀딩비 합계(150일, 숏이 받는 쪽 +): %.2f%%" % (df.fund.sum() * 100))
    half = df.index[0] + (df.index[-1] - df.index[0]) * 2 / 3
    rows = []
    for w, zi, zo, mg in itertools.product((24, 72, 168), (-1.0, -1.5, -2.0), (0.0, 1.0, 1.5), (0.0, 0.003, 0.006)):
        t = run(df, w, zi, zo, mg)
        if len(t) == 0: continue
        a = t[t["in"] < half]; b = t[t["in"] >= half]
        rows.append(dict(win_h=w, z_in=zi, z_out=zo, min_gain=mg, n=len(t), net=t.net.sum() * 100, is_=a.net.sum() * 100, oos=b.net.sum() * 100, n_oos=len(b),
                         win=(t.net > 0).mean() * 100, worst=t.worst.min() * 100, days_in=t.days.sum(), avg_days=t.days.mean(), fund=t.fund.sum() * 100))
    r = pd.DataFrame(rows); r.to_pickle("kimp_grid.pkl")
    pd.set_option("display.width", 220)
    print("설정 수", len(r), "| 전체 +", (r.net > 0).sum(), "| 앞·뒤 모두 +", ((r.is_ > 0) & (r.oos > 0)).sum(), "| 중앙값 %.2f%%" % r.net.median())
    print(r.sort_values("net", ascending=False).head(12).round(2).to_string(index=False))
