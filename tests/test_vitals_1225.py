"""프로그램 상태 한 줄 (12-25, core/vitals.py): 메모리·핸들·스레드·작업 수·루프 지연."""
import asyncio
import logging
import sys

from core import vitals
from core.loop_watch import LoopWatch


def test_memory_is_measured_on_this_platform():
    """Windows(ctypes)와 Linux(/proc) 둘 다 실제 값을 돌려준다. CI 는 Windows 에서 이 테스트를 돌린다."""
    m = vitals.memory_mb()
    assert m is not None and 5 < m < 100_000


def test_handle_count_only_on_windows():
    h = vitals.handle_count()
    if sys.platform == "win32":
        assert h is not None and h > 0
    else:
        assert h is None


async def test_snapshot_and_line():
    w = LoopWatch(warn_s=20, period=1)
    w.loop_seen = w.thread_seen = 1000.0
    w.step(1000.5)
    w.step(1004.0)                                           # 루프가 4초 동안 맥박을 못 찍음 (경고 기준 20초 아래)
    s = vitals.snapshot(w)
    assert s["threads"] >= 1 and s["tasks"] >= 1 and s["mem_mb"] > 0
    assert 2.9 < s["lag_max"] < 3.1                           # 맥박 간격 1초를 뺀 값
    assert vitals.snapshot(w)["lag_max"] == 0.0               # 물어본 뒤에는 다시 0 부터
    txt = vitals.line(s)
    assert txt.startswith("프로그램 상태: 메모리 ") and "스레드" in txt and "루프 지연 최대 3.0초" in txt
    assert "멈춘 횟수" not in txt
    w.stalls = 2
    assert "20초 넘게 멈춘 횟수 2번" in vitals.line(vitals.snapshot(w))


def test_line_without_optional_values():
    assert vitals.line({"threads": 3, "tasks": 5}) == "프로그램 상태: 스레드 3개 · 작업 5개"
    assert "던져 둔 것 2개" in vitals.line({"threads": 3, "tasks": 5, "bg": 2})


def test_pc_sleep_is_not_counted_as_loop_lag():
    w = LoopWatch(warn_s=20, period=1)
    w.loop_seen = w.thread_seen = 1000.0
    w.step(1001.0)
    w.step(1601.0)                                            # 감시 스레드까지 10분 멈춤 = PC 절전
    assert w.take_max_lag() < 1.0


async def test_vitals_loop_logs_once_then_hourly(caplog, monkeypatch):
    import main as app
    r = app.Runner.__new__(app.Runner)
    r.VITALS_FIRST_S, r.VITALS_EVERY_S = 0.01, 3600
    with caplog.at_level(logging.INFO, logger="main"):
        t = asyncio.create_task(r._vitals_loop())
        await asyncio.sleep(0.08)
        t.cancel()
        try:
            await t
        except asyncio.CancelledError:
            pass
    lines = [x.getMessage() for x in caplog.records if x.getMessage().startswith("프로그램 상태:")]
    assert len(lines) == 1 and "메모리" in lines[0]


def test_startup_delay_is_shortened_only_for_demo_smoke(monkeypatch):
    """빌드 검사가 데모로 잠깐 켜 볼 때만 주기 작업의 첫 대기를 줄인다. 실제 사용(페이퍼·실거래)은 그대로."""
    import types
    import main as app
    r = app.Runner.__new__(app.Runner)
    monkeypatch.delenv("DAYTRADE_SMOKE", raising=False)
    assert r._startup_delay(180) == 180.0                     # 설정이 아직 없어도 그대로
    r.settings = types.SimpleNamespace(mode="demo")
    assert r._startup_delay(180) == 180.0
    monkeypatch.setenv("DAYTRADE_SMOKE", "1")
    assert r._startup_delay(180) == 12.0 and r._startup_delay(5) == 5.0
    for mode in ("paper", "live"):
        r.settings = types.SimpleNamespace(mode=mode)
        assert r._startup_delay(180) == 180.0 and r._startup_delay(600) == 600.0
