"""오래된 분봉 캐시·일지 정리."""
from datetime import datetime, timedelta

from core.clock import KST
from storage.journal import Journal
from storage.logger_db import LoggerDB


def test_prune_candles_keeps_recent_and_daily(tmp_path):
    db = LoggerDB(str(tmp_path / "c.sqlite3"), "cache")
    old = (datetime.now() - timedelta(days=200)).isoformat()
    new = (datetime.now() - timedelta(days=10)).isoformat()
    db.cache_candles("005930", "1m", [(old, 1, 1, 1, 1, 1), (new, 1, 1, 1, 1, 1)])
    db.cache_candles("005930", "1d", [(old, 1, 1, 1, 1, 1)])
    assert db.prune_candles(130) == 1
    assert len(db.cached_candles("005930", "1m", "2000-01-01", "2100-01-01")) == 1
    assert len(db.cached_candles("005930", "1d", "2000-01-01", "2100-01-01")) == 1
    db.close()


def test_journal_prunes_only_old_files_of_same_market_and_mode(tmp_path):
    for n in ("kr_live_2026-01-01.jsonl", "kr_live_2026-11-30.jsonl", "us_live_2026-01-01.jsonl", "kr_paper_2026-01-01.jsonl"):
        (tmp_path / n).write_text("{}\n")
    j = Journal(tmp_path, "KR", "live", KST)
    j.write(datetime(2026, 12, 9, 9, 0, tzinfo=KST), "x")
    j.close()
    left = sorted(f.name for f in tmp_path.iterdir())
    assert "kr_live_2026-01-01.jsonl" not in left
    assert {"kr_live_2026-11-30.jsonl", "us_live_2026-01-01.jsonl", "kr_paper_2026-01-01.jsonl", "kr_live_2026-12-09.jsonl"} <= set(left)
