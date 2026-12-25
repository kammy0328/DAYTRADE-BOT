"""12-26: 리플레이를 별도 프로세스에서 (backtest/replay_worker.py). 결과는 같은 프로세스에서 돌린 것과 같아야 한다."""
import os
import sys
import time
from datetime import datetime

import pytest

from backtest import auto_tune as at
from backtest import replay_worker as rw
from backtest.barstore import BarStore
from backtest.market_replay import ReplayDataset
from tests.test_barstore_1226 import TZ, _market

OV = {"scanner.min_trading_amount": 0, "scanner.min_rvol": 0}


@pytest.fixture(scope="module")
def ds(tmp_path_factory):
    path = str(tmp_path_factory.mktemp("wk") / "daytrade_cache.sqlite3")
    syms, days, uni, pc = _market(path, n_sym=10, n_days=12, seed=8, thin=(9,))
    d = ReplayDataset({}, pc, {s: f"종목{s[-3:]}" for s in syms}, uni, store=BarStore(path, "Asia/Seoul", "09:00", days))
    yield d
    at.release_dataset(d)


def test_worker_starts_answers_and_exits(ds):
    w = rw.ReplayWorker(start_timeout=60).start()
    try:
        pid = w.ping()
        assert pid != os.getpid() and w.alive()
        with pytest.raises(rw.WorkerError, match="시세 묶음"):
            w.day("KR", OV, "", ds.days()[-1])                     # 묶음을 주기 전에는 계산하지 않는다
        assert w.alive()
    finally:
        proc = w.proc
        w.close()
    assert proc.poll() is not None and not w.alive()               # 끝내라고 하면 꺼진다


def test_worker_exits_when_parent_goes_away(ds):
    w = rw.ReplayWorker(start_timeout=60).start()
    proc = w.proc
    w.ping()
    w.conn.close()                                                 # 부모가 사라진 셈 (연결 끊김)
    t0 = time.monotonic()
    while proc.poll() is None and time.monotonic() - t0 < 20:
        time.sleep(0.1)
    assert proc.poll() is not None
    w._kill()


def test_start_failure_is_reported_not_hung():
    w = rw.ReplayWorker([sys.executable, "-c", "import sys; sys.exit(7)"], start_timeout=20)
    t0 = time.monotonic()
    with pytest.raises(rw.WorkerError, match="바로 꺼짐"):
        w.start()
    assert time.monotonic() - t0 < 10 and not w.alive()
    w2 = rw.ReplayWorker([sys.executable, "-c", "import time; time.sleep(30)"], start_timeout=1.5)
    with pytest.raises(rw.WorkerError, match="붙지 않음"):
        w2.start()
    assert w2.proc is None or w2.proc.poll() is not None           # 붙지 않은 프로세스는 끈다


def test_same_results_in_worker_as_in_process(ds, monkeypatch):
    """가짜 시장의 12-16 · 12-17 (매수·익절·청산이 나는 날): 작업 프로세스 결과 = 같은 프로세스 결과."""
    days = ds.days()[-3:-1]
    monkeypatch.setenv("DAYTRADE_REPLAY_PROCESS", "0")
    here = at._replay_blocking("KR", OV, ds, days)
    assert "_worker" not in ds.__dict__
    monkeypatch.setenv("DAYTRADE_REPLAY_PROCESS", "1")
    monkeypatch.setattr(at, "_WORKER_FAILS", [0])
    holds = []
    there = at._replay_blocking("KR", OV, ds, days, busy=lambda: holds.append(1) and False)
    w = ds.__dict__.get("_worker")
    assert w is not None and w.alive() and w.days_done == len(days)
    assert there == here and len(holds) == len(days)               # 하루 끝날 때마다 busy 를 본다
    assert w.mem_max > 10                                          # 작업 프로세스가 자기 메모리를 알려 온다
    assert sum(v["trades"] for v in here.values()) >= 2, "거래가 나지 않아 대조가 의미 없음"
    again = at._replay_blocking("KR", {**OV, "strategy.max_entries_per_symbol": 3}, ds, days[:1])
    assert ds.__dict__["_worker"] is w and w.days_done == len(days) + 1          # 같은 작업 프로세스를 이어 쓴다
    assert set(again) == {days[0].isoformat()}
    proc = w.proc
    import logging
    seen = []
    h = logging.Handler()
    h.emit = lambda rec: seen.append(rec.getMessage())
    at.log.addHandler(h)
    old_level = at.log.level
    at.log.setLevel(logging.INFO)
    try:
        at.release_dataset(ds)
    finally:
        at.log.removeHandler(h)
        at.log.setLevel(old_level)
    assert proc.poll() is not None and "_worker" not in ds.__dict__               # 묶음을 놓으면 작업 프로세스도 꺼진다
    assert any("리플레이 작업 프로세스를 껐습니다" in m and "계산한 날 3개" in m and "MB" in m for m in seen), seen


def test_stop_between_days_propagates(ds, monkeypatch):
    """탐색 중단(busy 가 예외를 던짐)은 예전처럼 그대로 올라간다. 작업 프로세스 실패로 삼켜지지 않는다."""
    from backtest.explore import Stop
    monkeypatch.setenv("DAYTRADE_REPLAY_PROCESS", "1")
    monkeypatch.setattr(at, "_WORKER_FAILS", [0])

    def stopper():
        raise Stop()
    with pytest.raises(Stop):
        at._replay_blocking("KR", OV, ds, ds.days()[-3:-1], busy=stopper)
    at.release_dataset(ds)


def test_falls_back_in_process_when_worker_cannot_start(ds, monkeypatch, caplog):
    monkeypatch.setenv("DAYTRADE_REPLAY_PROCESS", "1")
    monkeypatch.setattr(at, "_WORKER_FAILS", [0])
    monkeypatch.setattr(rw, "command", lambda: [sys.executable, "-c", "import sys; sys.exit(9)"])
    day = ds.days()[-2]
    out = at._replay_blocking("KR", OV, ds, [day])
    assert set(out) == {day.isoformat()} and at._WORKER_FAILS[0] == 1 and "_worker" not in ds.__dict__
    monkeypatch.setattr(at, "_WORKER_FAILS", [at.WORKER_MAX_FAILS])
    called = []
    monkeypatch.setattr(rw.ReplayWorker, "start", lambda self: called.append(1))
    at._replay_blocking("KR", OV, ds, [day])
    assert called == []                                            # 여러 번 실패하면 더 띄워 보지 않는다
    at.release_dataset(ds)


def test_worker_is_off_by_default_outside_installed_app(monkeypatch):
    monkeypatch.delenv("DAYTRADE_REPLAY_PROCESS", raising=False)
    assert rw.enabled() is False
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    assert rw.enabled() is True and rw.command() == [sys.executable, "--replay-worker"]
    monkeypatch.setenv("DAYTRADE_REPLAY_PROCESS", "0")
    assert rw.enabled() is False


def test_until_times_use_market_tz():
    assert datetime(2026, 12, 16, 9, 0, tzinfo=TZ).utcoffset().total_seconds() == 9 * 3600
