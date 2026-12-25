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


def test_cache_keep_days_covers_the_replay_window_even_around_long_holidays():
    """12-25: 분봉 캐시 보관을 130일 → 105일로 줄였다. 자동 판단이 쓰는 60거래일(+여유)이 연휴 철에도 그 안에 들어와야 한다."""
    from datetime import date, timedelta
    from backtest.auto_tune import KEEP_DAYS, LOOKBACK
    from backtest.toss_dataset import CACHE_KEEP_DAYS
    from core import krx_days as K
    need = max(KEEP_DAYS, LOOKBACK + 2) + 1                       # 오늘 포함
    worst, d = 0, date(2027, 1, 4)
    while d <= date(2027, 12, 30):
        if K.is_trading_day(d):
            n, x = 0, d
            while True:
                if K.is_trading_day(x):
                    n += 1
                    if n == need:
                        break
                x -= timedelta(days=1)
            worst = max(worst, (d - x).days)
        d += timedelta(days=1)
    assert worst == 97 and worst + 5 <= CACHE_KEEP_DAYS < 130      # 주말·임시공휴일 여유 5일은 남긴다
