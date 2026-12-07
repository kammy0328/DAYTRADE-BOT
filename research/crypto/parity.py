"""앱의 페이퍼 엔진(coin/positioning.py)을 4년 데이터에 그대로 돌려 백테스트와 같은 결과가 나오는지 확인."""
import sys, numpy as np, pandas as pd, tempfile
sys.path.insert(0, "/home/claude/daytrade_bot")
from coin.positioning import PositioningPaper
from events import data
d = data("BTCUSDT")
p = PositioningPaper(tempfile.mkdtemp()); p.hours = {}; p._save = lambda: None
ts = d.index.as_unit("s").astype("int64").values; o, h, l, acc = d.o.values, d.h.values, d.l.values, d.acc.values
for i in range(len(d) - 1):
    if acc[i] == acc[i]: p.hours[int(ts[i])] = float(acc[i])
    # 다음 시간 시가에 판단·진입, 그 시간의 고가·저가로 손절 확인, 24시간 뒤 시가에 정리
    t1 = int(ts[i + 1])
    pos = p.state["pos"]
    if pos and t1 - pos["t"] >= 24 * 3600: p.on_price(t1, o[i + 1])
    if len(p.hours) % 500 == 0:   # 오래된 값 정리 (속도)
        cut = t1 - (24 * 93) * 3600; p.hours = {k: v for k, v in p.hours.items() if k >= cut}
    p.on_hour(int(ts[i]), t1, o[i + 1])
    pos = p.state["pos"]
    if pos:
        worst = l[i + 1] if pos["side"] > 0 else h[i + 1]
        p.on_price(t1 + 1, worst)
        if p.state["pos"]: p.price = o[i + 1]
tr = pd.DataFrame(p.state["trades"]); p.state["trades"] = []
tr["t"] = pd.to_datetime(tr.t_in, unit="s")
print("거래", len(tr), "순익 %.1f%%" % (tr.net_pct.sum() * 100), "연도별", (tr.groupby(tr.t.dt.year).net_pct.sum() * 100).round(1).to_dict(), "손절", (tr.why == "손절").sum())
