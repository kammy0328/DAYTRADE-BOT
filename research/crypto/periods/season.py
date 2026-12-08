"""시간대·요일 패턴: 해마다 같은 방향인가 (BTC·ETH 1시간봉, 2023~2026)."""
import os
ROOT = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", ".."))
import sys, time as _t, statistics
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__))); sys.path.insert(0, ROOT)
from multi_period import load
for coin in ("BTC", "ETH"):
    t, o, h, l, c = load(coin)[:5]
    by_h = {}; by_d = {}
    for i in range(1, len(t)):
        r = c[i] / c[i - 1] - 1
        y = _t.gmtime(t[i]).tm_year
        hk = (_t.gmtime(t[i]).tm_hour + 9) % 24           # 한국 시각 (그 시간 봉의 시작)
        dk = _t.gmtime(t[i] + 9 * 3600).tm_wday
        by_h.setdefault(hk, {}).setdefault(y, []).append(r)
        by_d.setdefault(dk, {}).setdefault(y, []).append(r)
    print(f"\n== {coin} 한국 시각별 평균 시간 수익(bp) 2023 | 2024 | 2025 | 2026  (네 해 모두 같은 부호면 *)")
    for hk in range(24):
        ys = [statistics.mean(by_h[hk][y]) * 1e4 for y in (2023, 2024, 2025, 2026)]
        same = all(v > 0 for v in ys) or all(v < 0 for v in ys)
        print(f"  {hk:02d}시  " + " | ".join(f"{v:+6.2f}" for v in ys) + ("  *" if same else ""))
    print("  요일(월=0) 평균 시간 수익(bp)")
    for dk in range(7):
        ys = [statistics.mean(by_d[dk][y]) * 1e4 for y in (2023, 2024, 2025, 2026)]
        same = all(v > 0 for v in ys) or all(v < 0 for v in ys)
        print(f"  {dk}  " + " | ".join(f"{v:+6.2f}" for v in ys) + ("  *" if same else ""))
