"""tools/paper_progress.py: 가상매매 수익 단계 판정."""
import sqlite3

from storage.logger_db import SCHEMA
from tools import paper_progress as pp


def _trades(days, per_day, net):
    return [(f"2027-01-{d + 1:02d}", net) for d in range(days) for _ in range(per_day)]


def test_capital_matches_engine():
    from engine import PAPER_CAPITAL
    assert pp.PAPER_CAPITAL == PAPER_CAPITAL


def test_stage_none_when_too_few():
    r = pp.evaluate(_trades(4, 3, 1000), 10_000_000)
    assert r["stage"] == pp.STAGE_NONE and r["days"] == 4 and r["trades"] == 12


def test_stage_profit():
    r = pp.evaluate(_trades(5, 2, 1000), 10_000_000)
    assert r["stage"] == pp.STAGE_PROFIT and r["return_pct"] == 0.1


def test_stage_none_when_negative():
    assert pp.evaluate(_trades(6, 2, -1000), 10_000_000)["stage"] == pp.STAGE_NONE


def test_stage_stable():
    r = pp.evaluate(_trades(20, 2, 1000), 10_000_000)
    assert r["stage"] == pp.STAGE_STABLE and r["mdd_pct"] == 0.0


def test_stable_blocked_by_losing_half():
    t = [(d, -500.0) for d, _ in _trades(10, 2, 0)] + [(f"2027-02-{i + 1:02d}", 3000.0) for i in range(10) for _ in range(2)]
    r = pp.evaluate(t, 10_000_000)
    assert r["first_half_pct"] < 0 and r["stage"] == pp.STAGE_PROFIT


def test_stable_blocked_by_drawdown():
    t = _trades(20, 2, 10_000)
    t.insert(5, ("2027-01-03", -400_000))       # 고점 대비 4% 가까이 하락
    r = pp.evaluate(t, 10_000_000)
    assert r["mdd_pct"] > 3 and r["stage"] != pp.STAGE_STABLE


def test_check_market_filters_mode_and_date(tmp_path):
    con = sqlite3.connect(tmp_path / "daytrade.sqlite3")
    con.executescript(SCHEMA)
    con.execute("INSERT INTO trades(day, mode, net) VALUES('2026-12-22','paper',999999)")   # 시작일 전
    con.execute("INSERT INTO trades(day, mode, net) VALUES('2026-12-23','live',999999)")    # 실거래
    con.execute("INSERT INTO trades(day, mode, net) VALUES('2026-12-23','paper',5000)")
    con.execute("INSERT INTO kv(key, value) VALUES('paper:shadow_capital', '1000000')")
    con.execute("INSERT INTO orders(client_id, day, mode) VALUES('a','2026-12-23','live')")
    con.execute("INSERT INTO orders(client_id, day, mode) VALUES('b','2026-12-22','live')")
    con.commit()
    con.close()
    r = pp.check_market(tmp_path, "KR", "2026-12-23")
    assert r["trades"] == 1 and r["return_pct"] == 0.5 and r["live_orders"] == 1
    assert pp.check_market(tmp_path, "US", "2026-12-23")["error"]
