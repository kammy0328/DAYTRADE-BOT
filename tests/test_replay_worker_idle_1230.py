"""12-30: 전략 비교가 장중 대기(_hold)로 몇 시간 멈춘 사이 작업 프로세스가 스스로 꺼지면(IDLE_EXIT_S 15분),
다음 날 계산이 '작업 프로세스가 꺼져 있음' 으로 실패하고 그 묶음을 본 프로세스에서 다시 계산했다
(12-29 15:45 시작한 국내 표 계산 → 23:10 미국 개장으로 멈춤 → 12-30 06:00:05 경고와 Traceback).
대기가 끝난 뒤 꺼진 작업 프로세스는 조용히 새로 띄워 이어서 계산해야 한다."""
import logging

import pytest

from backtest import auto_tune as at
from backtest.barstore import BarStore
from backtest.market_replay import ReplayDataset
from tests.test_barstore_1226 import _market

OV = {"scanner.min_trading_amount": 0, "scanner.min_rvol": 0}


@pytest.fixture(scope="module")
def ds(tmp_path_factory):
    path = str(tmp_path_factory.mktemp("wk_idle") / "daytrade_cache.sqlite3")
    syms, days, uni, pc = _market(path, n_sym=10, n_days=12, seed=8, thin=(9,))
    d = ReplayDataset({}, pc, {s: f"종목{s[-3:]}" for s in syms}, uni, store=BarStore(path, "Asia/Seoul", "09:00", days))
    yield d
    at.release_dataset(d)


def test_worker_that_idled_out_during_hold_is_restarted(ds, monkeypatch):
    days = ds.days()[-4:-1]
    monkeypatch.setenv("DAYTRADE_REPLAY_PROCESS", "0")
    here = at._replay_blocking("KR", OV, ds, days)

    monkeypatch.setenv("DAYTRADE_REPLAY_PROCESS", "1")
    monkeypatch.setattr(at, "_WORKER_FAILS", [0])
    first = []

    def busy():
        # 첫날 계산이 끝난 뒤 장중 대기 동안 작업 프로세스가 혼자 끝난 상황 (일 없이 15분 → 스스로 종료)
        w = ds.__dict__.get("_worker")
        if not first and w is not None:
            first.append(w)
            w.proc.kill()
            w.proc.wait(10)
        return False

    seen = []
    h = logging.Handler()
    h.emit = lambda rec: seen.append(rec.getMessage())
    at.log.addHandler(h)
    old = at.log.level
    at.log.setLevel(logging.INFO)
    try:
        there = at._replay_blocking("KR", OV, ds, days, busy=busy)
    finally:
        at.log.removeHandler(h)
        at.log.setLevel(old)
    assert there == here
    assert not any("작업 프로세스 실패" in m for m in seen), seen     # 실패로 보고 본 프로세스에서 다시 계산하지 않는다
    w2 = ds.__dict__.get("_worker")
    assert w2 is not None and w2 is not first[0] and w2.alive()
    assert w2.days_done == len(days) - 1                               # 남은 날은 새 작업 프로세스가 계산
    at.release_dataset(ds)
