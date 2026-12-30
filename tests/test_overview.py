"""전체 현황판: 미국은 원화 환산, 코인 페이퍼는 오늘 실현 + 평가 손익."""
import time

from coin.kimp import KimpMonitor, Quote
from coin.overview import build_overview
from coin.positioning import PositioningPaper


async def test_overview_rows(settings, tmp_path, monkeypatch):
    import backtest.auto_tune as at, backtest.walkforward as wf, config.settings as cs
    for mod in (at, wf, cs):
        monkeypatch.setattr(mod, "DATA_DIR", tmp_path)
    from engine import Engine
    settings.mode = "demo"
    e = Engine(settings)
    k = KimpMonitor(tmp_path)
    k.q = Quote(time.time(), 65_000_000.0, 48_000.0, 1350.0, 1320.0)
    k.state["trades"] = [{"t_out": time.time(), "net_krw": 12_000.0}, {"t_out": time.time() - 3 * 86400, "net_krw": -2_000.0}]
    f = PositioningPaper(tmp_path)
    f.price = 49_000.0
    f.state["pos"] = {"t": time.time() - 3600, "side": 1, "px": 48_000.0, "ratio": 0.6, "notional": 1_000_000.0, "qty": 0.02}
    ov = build_overview({"KR": e}, k, f)
    rows = {r["key"]: r for r in ov["rows"]}
    assert ov["fx"] == 1320.0 and set(rows) == {"KR", "KIMP", "USDT", "FUT", "SAVE"}
    assert rows["SAVE"]["hold"] and rows["SAVE"]["running"] is False and rows["SAVE"]["cum"] == 0.0      # 모으기는 꺼진 채로 따로 표시
    assert rows["KR"]["kind"] == "demo" and rows["KR"]["running"] is False       # 정지 상태로 시작
    assert rows["KIMP"]["cum"] == 10_000.0 and rows["KIMP"]["today"] == 12_000.0 and len(rows["KIMP"]["days"]) == 2
    assert rows["FUT"]["positions"] == 1 and abs(rows["FUT"]["today"] - (1000 / 48_000 - 0.0012) * 1_000_000) < 1
    e.db.close()
