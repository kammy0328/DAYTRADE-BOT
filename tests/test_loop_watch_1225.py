"""12-25: 루프가 오래 멈추면 멈춘 곳을 기록하고, PC 절전과 프로그램 멈춤을 구분한다."""
import asyncio
import logging
import time

import main
from core.loop_watch import LoopWatch


def _heavy_work_in_loop(sec):                      # 루프 안에서 오래 걸리는 계산 흉내
    time.sleep(sec)


async def test_stall_logs_where_and_recovery(caplog):
    w = LoopWatch(warn_s=0.2, period=0.03)
    with caplog.at_level(logging.WARNING, logger="stall"):
        w.start(asyncio.get_running_loop())
        await asyncio.sleep(0.1)
        assert w.stalls == 0
        _heavy_work_in_loop(0.6)
        await asyncio.sleep(0.2)
        w.stop()
    msgs = [r.getMessage() for r in caplog.records]
    assert w.stalls == 1
    assert any("멈춰 있습니다" in m and "_heavy_work_in_loop" in m for m in msgs), msgs
    assert any("멈췄다가 다시 돕니다" in m for m in msgs), msgs
    assert not w.was_frozen(60)                                   # 감시 스레드는 계속 돌았다 = PC 절전이 아님


def test_system_freeze_is_not_counted_as_stall():
    w = LoopWatch(warn_s=20, period=1)
    w._tid = None
    t = time.time()
    w.loop_seen = w.thread_seen = t
    w.step(t + 1)
    assert w.was_frozen(180, now=t + 181)                         # 루프가 감시 스레드보다 먼저 깨어나도 절전으로 읽는다
    assert not w.was_frozen(180, now=t + 3)                       # 감시가 방금 돌았으면 절전이 아님
    w.step(t + 181)                                               # 감시 스레드도 3분 동안 못 돎 → PC 전체가 멈춤
    assert w.stalls == 0 and w.was_frozen(180, now=t + 185)
    w.step(t + 182)
    assert w.stalls == 0                                          # 깨어난 직후를 루프 멈춤으로 잘못 세지 않음
    w.loop_seen = t + 182
    for i in range(183, 211):                                     # 감시는 1초마다 도는데 루프만 28초 조용함 → 프로그램 멈춤
        w.step(t + i)
    assert w.stalls == 1


async def test_wake_message_tells_sleep_from_stall(monkeypatch, caplog):
    class W:
        def __init__(self, frozen):
            self.f = frozen

        def was_frozen(self, s):
            return self.f
    alerts = []

    class E:
        rec = type("R", (), {"run": staticmethod(lambda: asyncio.sleep(0))})()

        def _alert(self, kind, msg):
            alerts.append(msg)
    for frozen, word in ((True, "PC 가 약"), (False, "프로그램이 약")):
        alerts.clear()
        clock = iter([1000.0, 1200.0, 1200.1, 1200.2])
        monkeypatch.setattr("time.time", lambda: next(clock))
        t = asyncio.create_task(main.watch_sleep_resume({"KR": E()}, None, period=0.01, gap=60, watch=W(frozen)))
        for _ in range(50):
            await asyncio.sleep(0.01)
            if alerts:
                break
        t.cancel()
        monkeypatch.undo()
        assert alerts and alerts[0].startswith(word), alerts
