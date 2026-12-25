"""12-25: 매매 기록·설정 매일 백업, 기록 DB 안의 스캐너 분봉 캐시 정리."""
import json
import sqlite3
import zipfile
from datetime import datetime, timedelta

from core import backup as B
from storage.logger_db import LoggerDB


def _data(tmp_path):
    d = tmp_path / "data"
    d.mkdir()
    db = LoggerDB(str(d / "daytrade.sqlite3"), "paper")
    db.kv_set("saver", {"on": True, "amount": 5000})
    db._exec("INSERT INTO trades(day, mode, symbol, name, entry_time, exit_time, qty, entry_price, exit_price, gross, costs, net, reason) "
             "VALUES('2026-12-24','paper','005930','삼성전자','2026-12-24T09:10:00','2026-12-24T09:40:00',3,100,110,30,1,29,'TP')")
    old = (datetime.now() - timedelta(days=80)).isoformat()
    new = (datetime.now() - timedelta(days=3)).isoformat()
    db.cache_candles("005930", "1m", [(old, 1, 1, 1, 1, 1), (new, 1, 1, 1, 1, 1)])
    db.cache_candles("005930", "1d", [(old, 1, 1, 1, 1, 1)])
    db.close()
    LoggerDB(str(d / "daytrade_cache.sqlite3"), "cache").close()                   # 분봉 캐시 DB: 백업에 넣지 않는다
    (d / "advisor.json").write_text('{"cash": 1}', encoding="utf-8")
    (d / "wf_matrix_kr.json").write_text("{}", encoding="utf-8")
    for secret in ("keys.bin", "vault.bin", "vault_hint.json", "vault_guard.json"):
        (d / secret).write_text("SECRET", encoding="utf-8")
    (d / "coin_hist_btc.json").write_text("[]", encoding="utf-8")                  # 다시 받을 수 있는 큰 시세
    (d / "toss_orders.json").write_text("[]", encoding="utf-8")
    (d / "bot.log").write_text("log", encoding="utf-8")
    return d


def test_backup_holds_core_tables_and_state_but_no_keys_or_caches(tmp_path):
    d = _data(tmp_path)
    info = B.run(d, "1.1.174", datetime(2026, 12, 25, 16, 30, tzinfo=B.KST))
    z = d / "backup" / "DaytradeBot-backup-2026-12-25.zip"
    assert z.exists() and info["name"] == z.name and info["db"]["daytrade.sqlite3"]["trades"] == 1
    with zipfile.ZipFile(z) as f:
        names = set(f.namelist())
        assert names == {"db/daytrade.sqlite3", "state/advisor.json", "state/wf_matrix_kr.json", "manifest.json"}
        assert not any(b"SECRET" in f.read(n) for n in names)
        f.extract("db/daytrade.sqlite3", tmp_path / "x")
        man = json.loads(f.read("manifest.json"))
    assert man["version"] == "1.1.174" and man["skipped"] == []
    con = sqlite3.connect(tmp_path / "x" / "db" / "daytrade.sqlite3")
    tabs = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert {"trades", "kv"} <= tabs and "candles_cache" not in tabs                 # 분봉 캐시 표는 뺀다
    assert con.execute("SELECT symbol, net FROM trades").fetchall() == [("005930", 29.0)]
    assert json.loads(con.execute("SELECT value FROM kv WHERE key='paper:saver'").fetchone()[0])["amount"] == 5000
    con.close()
    db = LoggerDB(str(tmp_path / "x" / "db" / "daytrade.sqlite3"), "paper")         # 되돌린 파일로 프로그램이 그대로 열린다
    assert db.kv_get("saver")["on"] and len(db.trades_for_day("2026-12-24")) == 1
    db.close()
    assert not list((d / "backup").glob(".tmp-*")) and not list((d / "backup").glob("*.part"))


def test_due_once_a_day_after_close_and_keeps_fourteen(tmp_path):
    d = _data(tmp_path)
    kst = B.KST
    assert B.due(d, datetime(2026, 12, 25, 9, 0, tzinfo=kst))                       # 백업이 하나도 없으면 바로
    for i in range(16):
        B.run(d, "v", datetime(2026, 12, 1, 16, 30, tzinfo=kst) + timedelta(days=i))
    assert len(B.list_backups(d)) == 16                                             # 20개까지는 그대로 둔다
    import os
    for i, p in enumerate(sorted((d / "backup").glob("*.zip"))):                    # 만든 순서(파일 시각)를 날짜 순으로 맞춘다
        os.utime(p, (1_700_000_000 + i * 86400, 1_700_000_000 + i * 86400))
    for i in range(16, 24):
        p = d / "backup" / f"DaytradeBot-backup-2026-12-{1 + i:02d}.zip"
        B.run(d, "v", datetime(2026, 12, 1, 16, 30, tzinfo=kst) + timedelta(days=i))
        os.utime(p, (1_700_000_000 + i * 86400, 1_700_000_000 + i * 86400))
        B.prune(d)
    files = B.list_backups(d)
    assert len(files) == B.KEEP == 20 and files[0].name.endswith("2026-12-05.zip") and files[-1].name.endswith("2026-12-24.zip")
    assert not B.due(d, datetime(2026, 12, 24, 23, 0, tzinfo=kst))                  # 오늘 것이 있으면 다시 안 만듦
    assert B.due(d, datetime(2026, 12, 25, 16, 5, tzinfo=kst))                      # 장이 끝난 뒤에
    st = B.status(d)
    assert st["n"] == 20 and st["last"]["day"] == "2026-12-24" and st["last"]["size"] > 0


def test_same_day_backup_never_overwrites_the_earlier_one(tmp_path):
    """기록이 깨진 뒤에 만든 백업이 그날의 멀쩡한 백업을 지우면 안 된다: 같은 날 다시 만들면 시각을 붙인 새 파일."""
    d = _data(tmp_path)
    t = datetime(2026, 12, 25, 16, 30, tzinfo=B.KST)
    a = B.run(d, "v", t)
    first = (d / "backup" / a["name"]).read_bytes()
    (d / "daytrade.sqlite3").write_bytes(b"not a database")                          # 기록 DB 가 깨짐
    b = B.run(d, "v", t + timedelta(hours=2))
    assert b["name"] != a["name"] and b["name"].startswith("DaytradeBot-backup-2026-12-25-") and b["skipped"]
    assert (d / "backup" / a["name"]).read_bytes() == first                          # 앞의 백업은 그대로
    assert not B.due(d, t + timedelta(hours=3)) and B.status(d)["last"]["day"] == "2026-12-25"


def test_before_morning_only_when_last_backup_is_old(tmp_path):
    import os
    d = _data(tmp_path)
    kst = B.KST
    a = B.run(d, "v", datetime(2026, 12, 16, 16, 30, tzinfo=kst))
    p = d / "backup" / a["name"]
    now = datetime(2026, 12, 17, 9, 0, tzinfo=kst)
    os.utime(p, (now.timestamp() - 17 * 3600, now.timestamp() - 17 * 3600))
    import time as _t
    real = _t.time
    try:
        _t.time = lambda: now.timestamp()
        assert not B.due(d, now)                                                    # 어제 16시 백업이 있으면 오늘 장중에는 기다린다
        os.utime(p, (now.timestamp() - 40 * 3600, now.timestamp() - 40 * 3600))
        assert B.due(d, now)                                                        # 30시간 넘게 없었으면 바로
    finally:
        _t.time = real


def test_scan_cache_inside_trade_db_is_pruned_but_cache_db_is_left_alone(tmp_path):
    d = _data(tmp_path)
    assert [p.name for p in B.trade_dbs(d)] == ["daytrade.sqlite3"]
    assert B.upkeep(d) == 1                                                         # 80일 지난 1분봉 한 줄
    db = LoggerDB(str(d / "daytrade.sqlite3"), "paper")
    assert len(db.cached_candles("005930", "1m", "2000-01-01", "2100-01-01")) == 1
    assert len(db.cached_candles("005930", "1d", "2000-01-01", "2100-01-01")) == 1  # 일봉은 그대로
    db.close()
    assert B.upkeep(d) == 0


def test_leftovers_from_an_interrupted_backup_are_cleaned(tmp_path):
    import os
    d = _data(tmp_path)
    b = d / "backup"
    b.mkdir()
    old_part, old_tmp, new_part = b / "DaytradeBot-backup-2026-12-20.zip.part", b / ".tmp-010101", b / "x.zip.part"
    old_part.write_text("x"); old_tmp.mkdir(); (old_tmp / "f").write_text("x"); new_part.write_text("x")
    for p in (old_part, old_tmp):
        os.utime(p, (1_700_000_000, 1_700_000_000))
    B.run(d, "v", datetime(2026, 12, 25, 16, 30, tzinfo=B.KST))
    assert not old_part.exists() and not old_tmp.exists() and new_part.exists()      # 방금 만든 것(다른 백업이 쓰는 중일 수 있음)은 둔다
    assert [p.name for p in B.list_backups(d)] == ["DaytradeBot-backup-2026-12-25.zip"]
