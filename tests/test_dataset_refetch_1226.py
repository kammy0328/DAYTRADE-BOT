"""12-26 (PC 1.1.184 기록): 다시 켤 때마다 같은 시세를 또 받던 두 가지.

1) 전 종목 일봉: 다시 켠 직후 미국 5,040종목(03:19 저장) · 국내 2,553종목(03:27 저장)을 또 받았다. 국내는 쓸 수 있는 파일이
   있었는데도 조합 탐색(일봉 78개 필요)이 다시 받았다: '최근 2일'(22개)만 찾는 계산이 받아 둔 파일이었다고 본다 (미국은 까닭 미확인).
   → 누가 받든 가장 긴 기간만큼 받고, 한 시장은 한 번에 한 곳만 받고, 새로 받을 때는 까닭을 기록에 남긴다.
2) 분봉: 300개가 안 되는 '얇은 날'(거래가 뜸한 종목 · 일찍 닫은 날의 전 종목)은 묶음을 만들 때마다 다시 받았다
   (미국 묶음 한 번에 5분 넘게, 03:45:08~03:50:31). → 다시 받아도 그대로였던 날은 20시간 동안 건너뛴다.
"""
import asyncio
import logging
import time
from datetime import datetime, timedelta

from backtest import auto_tune as AT
from backtest import toss_dataset as TD
from broker.base_client import BrokerError
from config.settings import load_settings
from core.clock import KST
from storage.logger_db import LoggerDB

THIN = "000030"          # 하루 120봉만 있는 종목 (300개를 영영 못 넘김)


def _cli(days, syms, daily_log, minute_log, fail_minute=None, thin_n=None):
    fail_minute = fail_minute if fail_minute is not None else set()
    thin_n = thin_n if thin_n is not None else {"n": 120}

    class Cli:
        async def _request(self, method, path, group, params=None):
            if path.endswith("/stocks/all"):
                daily_log.append(("ALL", params["market"]))
                return [{"symbol": s, "name": s} for s in syms] if params["market"] == "KOSPI" else []
            return {"candles": []}

        async def get_daily_candles(self, s, n):
            daily_log.append((s, n))
            await asyncio.sleep(0)
            px = 1000.0 + (int(s) % 7) * 500 if s.isdigit() else 5000.0
            return [{"t": datetime.combine(d, datetime.min.time(), tzinfo=KST), "o": px, "h": px, "l": px, "c": px,
                     "v": 1e6 + (int(s) % 13 if s.isdigit() else 0)} for d in days]

        async def get_candles_1m(self, s, n, before=None):
            d = (before - timedelta(seconds=1)).date()
            minute_log.append((s, d))
            if (s, d) in fail_minute:
                raise BrokerError(429, "한도 초과")
            st = datetime.combine(d, datetime.min.time(), tzinfo=KST).replace(hour=9)
            k = thin_n["n"] if s == THIN else 390
            rows = [{"t": st + timedelta(minutes=i), "o": 1.0, "h": 1.0, "l": 1.0, "c": 1.0, "v": 1.0} for i in range(k)]
            return [b for b in rows if b["t"] <= before][-n:]
    return Cli()


def _setup(tmp_path, monkeypatch, n_syms=8):
    TD._DAILY.clear()
    TD._DISK_WHY.clear()
    today = datetime.now(KST).date()
    days = [today - timedelta(days=i) for i in range(8, 0, -1)]
    syms = [f"{i * 10:06d}" for i in range(1, n_syms + 1)]             # 000010 … (000030 = 얇은 종목)
    s = load_settings("paper", market="KR")
    s.db_path = str(tmp_path / "daytrade.sqlite3")
    clock = {"now": datetime.now(KST)}
    monkeypatch.setattr(TD, "_now", lambda tz: clock["now"].astimezone(tz))
    monkeypatch.setattr(time, "time", lambda: clock["now"].timestamp())
    return s, days, syms, clock


def test_floor_covers_every_caller():
    # 조합 탐색·자동 판단은 최근 LOOKBACK 거래일 + 여유 2일까지 찾는다. 이보다 짧게 받아 두면 파일을 못 쓰고 다시 받는다
    assert TD.DAILY_FLOOR_DAYS >= AT.LOOKBACK + 2
    assert TD.DAILY_FLOOR_DAYS >= AT.FIRST_DAYS + 2
    assert TD.DAILY_FLOOR_DAYS + 20 <= 200                              # 토스 일봉은 한 번에 200개까지 (한 종목 한 번 호출)


async def test_small_request_saves_a_file_everyone_can_use(tmp_path, monkeypatch):
    s, days, syms, clock = _setup(tmp_path, monkeypatch)
    dlog, mlog = [], []
    # 동전주 분봉 쌓기처럼 '최근 2일'만 찾는 계산이 먼저 받는다
    await TD.build_from_toss(s, "KR", 2, top_n=8, progress=lambda *_: None, cli=_cli(days, syms, dlog, mlog))
    got = [x for x in dlog if x[0] in syms]
    assert sorted(x[0] for x in got) == syms and {x[1] for x in got} == {TD.DAILY_FLOOR_DAYS + 20}   # 22개가 아니라 82개
    at, n, _, _ = TD._load_daily_disk(tmp_path / "cache" / "daily_KR.json.gz", TD.DAILY_FLOOR_DAYS + 20, None, time.time())
    assert n == TD.DAILY_FLOOR_DAYS + 20
    # 프로그램을 다시 켠 뒤, 조합 탐색처럼 긴 기간(58일 → 일봉 78개)을 찾는 계산: 예전에는 여기서 전 종목을 다시 받았다
    TD._DAILY.clear()
    dlog.clear()
    await TD.build_from_toss(s, "KR", 58, top_n=8, progress=lambda *_: None, cli=_cli(days, syms, dlog, mlog))
    assert [x for x in dlog if x[0] in syms] == []
    # 더 긴 기간(100일)을 찾으면 그만큼 받는다 (walkforward 명령줄)
    TD._DAILY.clear()
    dlog.clear()
    await TD.build_from_toss(s, "KR", 100, top_n=8, progress=lambda *_: None, cli=_cli(days, syms, dlog, mlog))
    assert {x[1] for x in dlog if x[0] in syms} == {120}
    TD._DAILY.clear()


async def test_two_builds_at_once_fetch_daily_once(tmp_path, monkeypatch):
    s, days, syms, clock = _setup(tmp_path, monkeypatch)
    lane = load_settings("paper", market="KR")
    lane.db_path = str(tmp_path / "daytrade_kr_penny.sqlite3")
    lane.lane = "penny"
    monkeypatch.setattr("config.settings.DATA_DIR", tmp_path)
    dlog, mlog = [], []
    cli = _cli(days, syms, dlog, mlog)
    a, b = await asyncio.gather(
        TD.build_from_toss(s, "KR", 6, top_n=8, progress=lambda *_: None, cli=cli),
        TD.build_from_toss(lane, "KR", 2, top_n=8, progress=lambda *_: None, cli=cli, band=(0, 1e18)))
    got = [x[0] for x in dlog if x[0] in syms]
    assert sorted(got) == syms                                          # 종목마다 한 번 (예전: 두 계산이 각자 전 종목을 받음)
    assert sum(1 for x in dlog if x == ("ALL", "KOSPI")) == 1
    assert a.days() and b.days()
    for ds in (a, b):
        ds.close()
    TD._DAILY.clear()


async def test_thin_day_is_refetched_once_more_then_left_alone(tmp_path, monkeypatch, caplog):
    s, days, syms, clock = _setup(tmp_path, monkeypatch)
    dlog, mlog = [], []
    fail: set = set()
    thin_n = {"n": 120}

    async def build(n_days=4):
        mlog.clear()
        ds = await TD.build_from_toss(s, "KR", n_days, top_n=8, progress=lambda *_: None,
                                      cli=_cli(days, syms, dlog, mlog, fail, thin_n))
        used = ds.days()
        counts = {d: ds.store.count(THIN, d) for d in used}
        ds.close()
        return used, sorted(set(mlog)), counts

    used, calls, counts = await build()
    assert {d for sym, d in calls if sym == THIN} == set(used) and set(counts.values()) == {120}
    assert {sym for sym, _ in calls} >= set(syms)                        # 처음: 전부 받는다
    # 두 번째: 다 받은 종목은 안 받고, 얇은 날만 한 번 더 받아 본다 (처음 받은 것이 중간에 끊긴 것일 수 있으므로)
    used, calls, counts = await build()
    assert calls == [(THIN, d) for d in sorted(used)] and set(counts.values()) == {120}
    # 세 번째부터: 두 번 봐도 그대로였던 날은 받지 않는다 (예전: 묶음을 만들 때마다 받음)
    for _ in range(3):
        used, calls, counts = await build()
        assert calls == [] and set(counts.values()) == {120}            # 캐시에 든 봉은 그대로 쓴다
    # 기간이 늘어 처음 보는 날이 끼면 그 날만 받는다
    used6, calls, _ = await build(6)
    new_days = sorted(set(used6) - set(used))
    assert len(new_days) == 2 and sorted({d for _, d in calls}) == new_days
    # 20시간이 지나면 한 번 다시 받아 본다 (받다가 일부만 들어온 날이 있어도 스스로 채워지게)
    clock["now"] += timedelta(hours=21)
    used, calls, _ = await build()
    assert calls == [(THIN, d) for d in sorted(used)]
    _, calls, _ = await build()
    assert calls == []
    # 다시 받았더니 봉이 늘어난 날은 '그대로'가 아니다 → 다음에 한 번 더 확인한 뒤에야 건너뛴다
    clock["now"] += timedelta(hours=21)
    thin_n["n"] = 200
    used, calls, counts = await build()
    assert calls == [(THIN, d) for d in sorted(used)] and set(counts.values()) == {200}
    used, calls, _ = await build()
    assert calls == [(THIN, d) for d in sorted(used)]
    _, calls, _ = await build()
    assert calls == []
    TD._DAILY.clear()


async def test_failed_or_too_early_refetch_is_not_remembered(tmp_path, monkeypatch):
    s, days, syms, clock = _setup(tmp_path, monkeypatch)
    dlog, mlog = [], []
    fail: set = set()

    async def build():
        mlog.clear()
        ds = await TD.build_from_toss(s, "KR", 4, top_n=8, progress=lambda *_: None, cli=_cli(days, syms, dlog, mlog, fail))
        used = ds.days()
        ds.close()
        return used, sorted(set(mlog))

    used, _ = await build()
    last = max(used)
    # 다시 받다가 오류(한도 초과)가 난 날은 적지 않는다 → 다음에 또 받는다
    fail.add((THIN, last))
    _, calls = await build()
    assert (THIN, last) in calls
    _, calls = await build()
    assert calls == [(THIN, last)]                                      # 오류 났던 날만 남음
    fail.clear()
    _, calls = await build()
    assert calls == [(THIN, last)]                                      # 이번엔 오류 없이 그대로 → 이제 적힘
    _, calls = await build()
    assert calls == []
    TD._DAILY.clear()

    # 장이 끝나고 30분이 지나기 전에 받은 것은 적지 않는다 (그날 봉이 아직 다 안 들어왔을 수 있다)
    s2, days2, syms2, clock2 = _setup(tmp_path / "b", monkeypatch)
    (tmp_path / "b").mkdir(exist_ok=True)
    last2 = days2[-1]
    end = datetime.combine(last2, datetime.min.time(), tzinfo=KST).replace(hour=9) + timedelta(minutes=391)
    clock2["now"] = end + timedelta(minutes=10)
    dlog2, mlog2 = [], []

    async def build2():
        mlog2.clear()
        ds = await TD.build_from_toss(s2, "KR", 4, top_n=8, progress=lambda *_: None, cli=_cli(days2, syms2, dlog2, mlog2))
        ds.close()
        return sorted(set(mlog2))

    await build2()
    assert await build2() == [(THIN, d) for d in days2[-4:]]            # 두 번째: 얇은 날을 다시 봄. 마지막 날은 아직 이르다
    assert await build2() == [(THIN, last2)]                            # 앞의 세 날은 적혔고 마지막 날만 또 받는다
    clock2["now"] = end + timedelta(minutes=45)
    assert await build2() == [(THIN, last2)]                            # 30분이 지난 뒤 받은 것이 그대로면 적는다
    assert await build2() == []
    TD._DAILY.clear()


async def test_log_line_when_many_days_are_fetched_or_skipped(tmp_path, monkeypatch, caplog):
    """PC 기록만 보고도 얼마나 받고 얼마나 건너뛰었는지 알 수 있게 (많이 받았을 때는 늘, 많이 건너뛰었을 때는 한 시간에 한 번)."""
    TD._THIN_LOGGED.clear()
    s, days, syms, clock = _setup(tmp_path, monkeypatch, n_syms=60)
    dlog, mlog = [], []
    thin_all = {"n": 120}

    def cli():
        c = _cli(days, syms, dlog, mlog, thin_n=thin_all)
        orig = c.get_candles_1m

        async def thin_for_all(sym, n, before=None):          # 일찍 닫은 날처럼 전 종목이 얇다
            return await orig(THIN, n, before)
        c.get_candles_1m = thin_for_all
        return c

    async def build():
        caplog.clear()
        with caplog.at_level(logging.INFO, logger="dataset"):
            ds = await TD.build_from_toss(s, "KR", 4, top_n=60, progress=lambda *_: None, cli=cli())
        ds.close()
        return [r.getMessage() for r in caplog.records if "분봉: 모자란 날" in r.getMessage()]

    first = await build()
    assert len(first) == 1 and "그중 0개는" in first[0] and "건너뛴 날 0개" in first[0]      # 처음 받은 날은 아직 적지 않는다
    n_all = int(first[0].split("모자란 날 ")[1].split("개")[0].replace(",", ""))
    assert n_all >= 200
    second = await build()
    assert len(second) == 1 and f"그중 {n_all:,}개는" in second[0]                          # 다시 받아도 그대로 → 적힘
    third = await build()
    assert len(third) == 1 and "모자란 날 0개를 받음" in third[0] and f"건너뛴 날 {n_all:,}개" in third[0]
    assert await build() == []                                                              # 같은 말은 한 시간에 한 번
    TD._THIN_LOGGED.clear()
    TD._DAILY.clear()


async def test_build_survives_when_marks_cannot_be_read_or_written(tmp_path, monkeypatch, caplog):
    import sqlite3
    from core import repeat_log
    for k in ("thin-read", "thin-write"):                               # 다른 테스트에서 이미 경고했어도 다시 보이게
        repeat_log._FIRST.pop(k, None)
    s, days, syms, clock = _setup(tmp_path, monkeypatch)
    dlog, mlog = [], []

    def boom(self, *a, **k):
        raise sqlite3.OperationalError("database is locked")
    monkeypatch.setattr(LoggerDB, "tried_since", boom)
    monkeypatch.setattr(LoggerDB, "mark_tried", boom)
    with caplog.at_level(logging.WARNING, logger="dataset"):
        for _ in range(3):
            mlog.clear()
            ds = await TD.build_from_toss(s, "KR", 4, top_n=8, progress=lambda *_: None, cli=_cli(days, syms, dlog, mlog))
            used = ds.days()
            assert {d: ds.store.count(THIN, d) for d in used} == {d: 120 for d in used}
            ds.close()
    assert sorted(set(mlog)) == [(THIN, d) for d in sorted(used)]       # 표시가 없으니 예전처럼 매번 다시 받는다
    assert any("얇은 날 표시를 읽지 못해" in r.getMessage() for r in caplog.records)
    TD._DAILY.clear()


def test_tried_marks_roundtrip(tmp_path):
    db = LoggerDB(str(tmp_path / "x_cache.sqlite3"), "cache")
    now = 1_800_000_000.0
    assert db.tried_since(now - 100) == set()                           # 표가 없어도 됨 (처음 쓸 때 만든다)
    db.mark_tried([])
    db.mark_tried([("A", "2026-12-23", now, 120), ("B", "2026-12-23", now - 21 * 3600, 50),
                   ("C", "2026-11-01", now - 40 * 86400, 10)])
    assert db.tried_since(now - 20 * 3600) == {("A", "2026-12-23")}
    assert db.tried_since(now - 22 * 3600) == {("A", "2026-12-23"), ("B", "2026-12-23")}
    db.mark_tried([("B", "2026-12-23", now + 5, 55)])                   # 다시 적으면 시각이 바뀐다
    assert db.tried_since(now) == {("A", "2026-12-23"), ("B", "2026-12-23")}
    with db._lock:                                                      # 한 달 넘은 표시는 지워져 있다
        assert [r[0] for r in db._conn.execute("SELECT symbol FROM candles_tried ORDER BY symbol").fetchall()] == ["A", "B"]
    db.close()
    # 매매 기록 DB 에는 이 표를 만들지 않는다 (쓸 때만 생긴다)
    rec = LoggerDB(str(tmp_path / "rec.sqlite3"), "paper")
    with rec._lock:
        assert rec._conn.execute("SELECT COUNT(*) FROM sqlite_master WHERE name='candles_tried'").fetchone()[0] == 0
    rec.close()


async def test_log_says_why_the_file_was_not_used(tmp_path, monkeypatch, caplog):
    s, days, syms, clock = _setup(tmp_path, monkeypatch)
    p = tmp_path / "cache" / "daily_KR.json.gz"
    assert TD._load_daily_disk(p, 42, None, time.time()) is None and "없음" in TD._DISK_WHY[str(p)]
    TD._save_daily_disk(p, time.time(), 22, {"000010": "가"}, {"000010": []})
    assert TD._load_daily_disk(p, 78, None, time.time()) is None
    assert TD._DISK_WHY[str(p)] == "파일의 일봉 22개 < 필요한 78개"            # PC 에서 본 그 경우
    assert TD._load_daily_disk(p, 22, None, time.time() + 3 * 3600) is None and "2시간" in TD._DISK_WHY[str(p)]
    assert TD._load_daily_disk(p, 22, time.time() + 10, time.time() + 30 * 3600) is None
    assert "열렸다 닫힘" in TD._DISK_WHY[str(p)]
    assert TD._load_daily_disk(p, 22, None, time.time()) is not None and str(p) not in TD._DISK_WHY
    p.write_bytes(b"x")
    assert TD._load_daily_disk(p, 22, None, time.time()) is None and "읽지 못함" in TD._DISK_WHY[str(p)]
    # 새로 받을 때는 까닭을 기록에 남긴다 (다음에 PC 기록만 보고도 왜 다시 받았는지 알 수 있게)
    TD._save_daily_disk(p, time.time(), 22, {"000010": "가"}, {"000010": []})
    dlog, mlog = [], []
    with caplog.at_level(logging.INFO, logger="dataset"):
        ds = await TD.build_from_toss(s, "KR", 58, top_n=8, progress=lambda *_: None, cli=_cli(days, syms, dlog, mlog))
        ds.close()
    assert any("KR 전 종목 일봉을 새로 받습니다 (파일의 일봉 22개 < 필요한 78개)" in r.getMessage() for r in caplog.records)
    TD._DAILY.clear()


def test_store_count_and_forget_from_many_threads(tmp_path):
    """새로 받은 종목의 줄 수를 작업 스레드 여럿이 동시에 다시 센다 (toss_dataset._recount). forget 이 표를 훑는 동안 다른
    스레드가 칸을 적으면 'dictionary changed size during iteration' 이 난다 → 표에 적는 것도 잠금을 쥔 채로 해야 한다."""
    import threading
    from datetime import date
    from backtest.barstore import BarStore
    path = str(tmp_path / "c_cache.sqlite3")
    db = LoggerDB(path, "cache")
    days = [date(2026, 12, 1) + timedelta(days=i) for i in range(20)]
    syms = [f"{i:06d}" for i in range(60)]
    for s in syms[:5]:
        for d in days[:3]:
            st = datetime.combine(d, datetime.min.time(), tzinfo=KST).replace(hour=9)
            db.cache_candles(s, "1m", [((st + timedelta(minutes=i)).isoformat(), 1.0, 1.0, 1.0, 1.0, 1.0) for i in range(30)])
    store = BarStore(path, "Asia/Seoul", "09:00", days)
    held: list = []

    class Spy(dict):                                # 칸을 적는 순간 잠금을 쥐고 있었나
        def __setitem__(self, k, v):
            held.append(store._lock._is_owned())
            super().__setitem__(k, v)
    store._count, store._ohlc = Spy(), Spy()
    assert store.count(syms[0], days[0]) == 30 and store.ohlc(syms[0], days[0]) == (1.0, 1.0, 1.0, 1.0)
    assert store.ohlc(syms[9], days[0]) == (0.0, 0.0, 0.0, 0.0)
    assert held == [True, True, True]               # 예전: 줄 수·시고저종을 잠금 밖에서 적었다
    errs: list = []

    def work(k):
        try:
            for _ in range(5):
                for s in syms[k::6]:
                    got = TD._recount(store, s, days)
                    assert sum(got.values()) == (90 if s in syms[:5] else 0)
        except Exception as e:  # noqa: BLE001
            errs.append(repr(e))
    ts = [threading.Thread(target=work, args=(k,)) for k in range(6)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    store.close()
    db.close()
    assert errs == [] and all(held)
