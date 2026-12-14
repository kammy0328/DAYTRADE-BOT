"""12-14 '내가 매매한 건 신경 꺼': 봇이 산 적 없는 종목을 판 거래(사용자 주식 인수, 12-11 손오공)는 봇 장부에서 뺀다."""
from storage.logger_db import LoggerDB


def _ins(db, sql, args):
    db._exec(sql, args)


def test_split_adopted_moves_only_trades_without_bot_entry(tmp_path):
    db = LoggerDB(tmp_path / "d.sqlite3", "live")
    o = "INSERT INTO orders (client_id, day, mode, symbol, side, qty, purpose, state, filled_qty) VALUES (?,?,?,?,?,?,?,?,?)"
    _ins(db, o, ("en1", "2026-12-09", "live", "042000", "BUY", 50, "ENTRY", "FILLED", 50))
    _ins(db, o, ("ex1", "2026-12-09", "live", "042000", "SELL", 50, "EXIT", "FILLED", 50))
    _ins(db, o, ("ex2", "2026-12-11", "live", "066910", "SELL", 583, "EXIT", "FILLED", 583))
    t = "INSERT INTO trades (day, mode, symbol, name, entry_time, exit_time, qty, entry_price, exit_price, gross, costs, net, reason) " \
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)"
    _ins(db, t, ("2026-12-09", "live", "042000", "카페24", "a", "b", 50, 23400, 23650, 12500, 2718, 9782, "TRAILING_STOP"))
    _ins(db, t, ("2026-12-11", "live", "066910", "066910", "c", "d", 583, 1881, 1864, -9911, 2332, -12243, "TIME_CUT"))
    assert db.split_adopted("live") == (1, 1)
    assert db.cumulative()["net"] == 9782 and db.split_adopted("live") == (0, 0)
    assert {r["client_id"] for r in db._query("SELECT client_id FROM orders WHERE mode='live'")} == {"en1", "ex1"}
