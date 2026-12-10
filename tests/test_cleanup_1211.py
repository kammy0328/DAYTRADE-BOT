"""12-11 찌꺼기 파일 정리: 다시 받을 수 있는 것만, 중요한 파일은 그대로."""
from datetime import date

from core import cleanup


def _touch(p, n=10):
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(b"x" * n)
    return p


def test_cleanup_keeps_important_and_removes_junk(tmp_path):
    data, app = tmp_path / "user" / "data", tmp_path / "prog"
    upd = data / "update"
    for v in ("1.1.17", "1.1.99", "1.1.122", "1.1.125", "1.1.126", "1.1.128"):
        _touch(upd / f"DaytradeBot-Setup-{v}.exe")
        _touch(upd / f"DaytradeBot-Setup-{v}.log")
    _touch(upd / "DaytradeBot-Setup-1.1.122.log.retry")
    _touch(upd / "run_update.bat")
    keep = [_touch(data / f) for f in ("keys.bin", "daytrade.sqlite3", "daytrade_cache.sqlite3", "wf_matrix_kr.json",
                                       "bot.log", "bot.log.2026-12-10", "journal/kr_live_2026-12-10.jsonl")]
    old = [_touch(data / "bot.log.2026-10-01"), _touch(data / "journal/kr_live_2026-07-01.jsonl")]
    leg_keep = [_touch(app / "data" / f) for f in ("vault.bin", "daytrade.sqlite3")]
    leg_junk = [_touch(app / "data" / f) for f in ("daytrade_cache.sqlite3", "daytrade_us_cache.sqlite3-wal", "bot.log")]
    st = cleanup.run("1.1.126", "1.1.128", today=date(2026, 12, 11), data_dir=data, app_dir=app)
    left = sorted(p.name for p in upd.iterdir())
    assert left == ["DaytradeBot-Setup-1.1.125.exe", "DaytradeBot-Setup-1.1.125.log",     # 직전 버전 (되돌리기용)
                    "DaytradeBot-Setup-1.1.126.exe", "DaytradeBot-Setup-1.1.126.log",     # 지금 버전
                    "DaytradeBot-Setup-1.1.128.exe", "DaytradeBot-Setup-1.1.128.log",     # 최신
                    "run_update.bat"]
    assert all(p.exists() for p in keep + leg_keep)
    assert not any(p.exists() for p in old + leg_junk)
    assert st["n"] == 7 + 2 + 3


def test_cleanup_skips_while_update_pending_and_before_migration(tmp_path):
    data, app = tmp_path / "data", tmp_path / "prog"
    upd = data / "update"
    _touch(upd / "DaytradeBot-Setup-1.1.17.exe")
    _touch(upd / "pending.json")
    j = _touch(app / "data" / "daytrade_cache.sqlite3")                 # 아직 옮겨 오기 전 (사용자 폴더에 키 없음)
    cleanup.run("1.1.126", "", today=date(2026, 12, 11), data_dir=data, app_dir=app)
    assert (upd / "DaytradeBot-Setup-1.1.17.exe").exists() and j.exists()
