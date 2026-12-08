"""페이퍼 초기화: 가상 보유·기록을 지우고 운용 금액으로 다시 시작. 실거래 기록은 그대로."""
import time
from datetime import datetime

from core.models import Position


def _seed(e, mode):
    e.db.mode = mode
    now = datetime.now()
    e.db._exec("INSERT INTO trades(day,mode,symbol,name,entry_time,exit_time,qty,entry_price,exit_price,gross,costs,net,reason) "
               "VALUES('2026-12-01',?,'005930','삼성전자',?,?,1,100,110,10,1,9,'TAKE_PROFIT')", (mode, now.isoformat(), now.isoformat()))
    e.db.kv_set("2026-12-01:risk", {"x": 1})


def test_reset_clears_paper_only(settings):
    from engine import Engine
    settings.mode = "paper"
    e = Engine(settings)                        # 데모 시세 + 페이퍼 체결
    try:
        e.mode = "paper"
        _seed(e, "live")
        _seed(e, "paper")
        e.db.mode = "paper"
        e.db.kv_set("saver", {"on": True, "shares": 3})
        e.pf.positions["005930"] = Position("005930", "삼성전자", 10, 100.0, datetime.now())
        e.pf.realized_today = -5000.0
        e.paper.cash = 1.0
        e.risk.kill.active = True
        import asyncio
        r = asyncio.run(e.command("reset_paper"))
        assert r["ok"] and r["trades"] == 1 and r["positions"] == 1
        assert not e.pf.positions and e.pf.realized_today == 0 and not e.risk.kill.active
        assert e.paper.cash == settings.risk.capital
        assert e.db.cumulative()["trades"] == 0
        assert e.db.kv_get("saver")["shares"] == 3                      # 장기 모으기는 따로 (기본은 유지)
        e.db.mode = "live"
        assert e.db.cumulative()["trades"] == 1                          # 실거래 기록은 그대로
    finally:
        e.db.close()


def test_reset_refused_in_live(settings):
    from engine import Engine
    import asyncio
    settings.mode = "demo"
    e = Engine(settings)
    try:
        e.mode = "live"
        r = asyncio.run(e.command("reset_paper"))
        assert not r["ok"] and "페이퍼" in r["msg"]
    finally:
        e.db.close()


def test_coin_reset(tmp_path):
    from coin.kimp import KimpMonitor
    from coin.positioning import PositioningPaper
    k, f = KimpMonitor(tmp_path), PositioningPaper(tmp_path)
    k.state["trades"] = [{"t_out": time.time(), "net_krw": 1.0}]
    f.state["pos"] = {"t": time.time()}
    assert k.reset()["n"] == 1 and f.reset()["n"] == 1
    assert KimpMonitor(tmp_path).state["trades"] == [] and PositioningPaper(tmp_path).state["pos"] is None
