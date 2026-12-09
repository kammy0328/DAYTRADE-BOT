"""밤사이(종가 매수 → 다음 날 시가 매도) vs 장중 수익 (12-10). 야후 일봉 시가·종가.
국내 지수 ETF 는 밤사이 +, 장중 − 가 10년 넘게 이어짐. 비용은 동시호가 체결이면 수수료 0.015%×2 = 0.03%.
주의: 야후 국내 시가가 실제 09:00 단일가와 같은지 토스 일봉으로 확인해야 함 (앱에서 가상으로 먼저)."""
import numpy as np
from datetime import datetime
from fetch import get


def rows(sym):
    d = get(sym)
    return [(datetime.utcfromtimestamp(t + d["off"]).date(), o, c) for t, o, c in zip(d["t"], d["o"], d["c"]) if o and c]


def st(rets, n):
    eq = np.cumprod(1 + rets)
    cagr = eq[-1] ** (252 / n) - 1
    mdd = (eq / np.maximum.accumulate(eq) - 1).min()
    return f"연 {cagr * 100:+5.1f}% · 최대 하락 {mdd * 100:5.1f}%"


if __name__ == "__main__":
    for sym in ("069500.KS", "102110.KS"):
        r = rows(sym)
        c = np.array([x[2] for x in r]); o = np.array([x[1] for x in r]); days = [x[0] for x in r]
        ma = np.array([c[max(0, i - 149):i + 1].mean() for i in range(len(c))])
        for start in ("2012-01-01", "2018-01-01", "2022-01-01"):
            i0 = next(i for i, d in enumerate(days) if str(d) >= start)
            on = o[i0 + 1:] / c[i0:-1] - 1
            hold = c[i0 + 1:] / c[i0:-1] - 1
            filt = c[i0:-1] > ma[i0:-1]
            n = len(on)
            print(sym, start[:4], "보유", st(hold, n), "| 밤사이 0.03%", st(on - 0.0003, n), "| 0.05%", st(on - 0.0005, n),
                  "| 150일선 위일 때만", st(np.where(filt, on - 0.0003, 0), n))
