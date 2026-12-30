"""12-31: 업데이트로 프로그램을 끄는 동안 전략 비교 작업이 취소되면 finally 의 release_dataset() 이 리플레이 작업 프로세스를
끄는데, asyncio.to_thread 로 돌던 리플레이 스레드는 그대로 남아 다음 날을 시키다 '작업 프로세스가 꺼져 있음' 으로 실패했다.
그러면 경고·Traceback 을 남기고 이미 닫힌 시세 묶음으로 같은 묶음을 본 프로세스에서 다시 계산했다 (12-30 07:21:41,
17:52:47 두 번. 결과는 취소된 작업이라 버려진다). 내려놓은 묶음이면 다시 계산하지 말고 조용히 멈춰야 한다."""
import logging

import pytest

from backtest import auto_tune as at
from backtest.barstore import BarStore
from backtest.market_replay import ReplayDataset
from tests.test_barstore_1226 import _market

OV = {"scanner.min_trading_amount": 0, "scanner.min_rvol": 0}


@pytest.fixture()
def ds(tmp_path):
    path = str(tmp_path / "daytrade_cache.sqlite3")
    syms, days, uni, pc = _market(path, n_sym=10, n_days=12, seed=9, thin=(9,))
    d = ReplayDataset({}, pc, {s: f"종목{s[-3:]}" for s in syms}, uni, store=BarStore(path, "Asia/Seoul", "09:00", days))
    yield d
    at.release_dataset(d)


def _capture():
    seen = []
    h = logging.Handler()
    h.emit = lambda rec: seen.append(rec.getMessage())
    return seen, h


def test_released_dataset_stops_without_inprocess_recompute(ds, monkeypatch):
    days = ds.days()[-4:-1]
    monkeypatch.setenv("DAYTRADE_REPLAY_PROCESS", "1")
    monkeypatch.setattr(at, "_WORKER_FAILS", [0])
    calls = []

    def busy():
        # 첫날 계산이 끝난 뒤 프로그램 종료로 작업이 취소되어 finally 에서 묶음을 내려놓은 상황
        if not calls:
            calls.append(1)
            at.release_dataset(ds)
        return False

    fell_back = []
    real_run = at.asyncio.run

    def spy_run(coro):
        fell_back.append(1)
        return real_run(coro)

    monkeypatch.setattr(at.asyncio, "run", spy_run)
    seen, h = _capture()
    at.log.addHandler(h)
    old = at.log.level
    at.log.setLevel(logging.INFO)
    try:
        with pytest.raises(at.ReplayStopped):
            at._replay_blocking("KR", OV, ds, days, busy=busy)
    finally:
        at.log.removeHandler(h)
        at.log.setLevel(old)
    assert not fell_back                                                 # 본 프로세스에서 다시 계산하지 않는다
    assert not any("작업 프로세스 실패" in m for m in seen), seen
    assert ds.__dict__.get("_worker") is None                            # 내려놓은 묶음에 작업 프로세스를 새로 띄우지 않는다


def test_dataset_used_again_after_release_still_computes(ds, monkeypatch):
    """내려놓은 뒤 새로 시작한 계산(테스트·다음 자동 판단이 같은 객체를 다시 쓰는 경우)은 예전처럼 계산한다."""
    days = ds.days()[-3:-1]
    monkeypatch.setenv("DAYTRADE_REPLAY_PROCESS", "0")
    at.release_dataset(ds)
    out = at._replay_blocking("KR", OV, ds, days)
    assert len(out) == len(days)
