"""화면·매매 루프(asyncio)가 오래 멈추면 그때 하고 있던 일을 기록한다 (12-25).

12-24 하루에 'PC 가 약 1~5분 멈췄다가 깨어남' 경고가 13번 찍혔는데 실제 절전은 아니었다 (KeepAwake 로 막혀 있음).
루프 안에서 오래 걸리는 계산을 그대로 하면 그동안 화면·텔레그램·실시간 시세 처리가 모두 멈춘다. 무엇이 멈추게 했는지
기록이 없어 원인을 추측해야 했다 → 따로 도는 감시 스레드가 루프의 맥박을 보고, 20초 넘게 끊기면 루프 스레드가 그 순간
실행 중이던 코드 위치를 bot.log 에 남긴다 (한 번 멈출 때 한 번만).

감시 스레드까지 같이 멈췄으면 프로그램이 아니라 PC 전체가 멈춘 것(절전·최대 절전)으로 구분한다.
시각은 벽시계(time.time)로 잰다: 절전 감지(main.watch_sleep_resume)와 같은 시계이고, 절전 동안 멈추는 시계를 쓰면
절전을 프로그램 멈춤으로 잘못 읽는다.
"""
from __future__ import annotations

import logging
import os
import sys
import threading
import time
import traceback

log = logging.getLogger("stall")


class LoopWatch:
    def __init__(self, warn_s: float = 20.0, period: float = 1.0, max_logs: int = 200):
        self.warn_s, self.period, self.max_logs = float(warn_s), float(period), int(max_logs)
        now = time.time()
        self.loop_seen = now              # 루프가 마지막으로 맥박을 찍은 때
        self.thread_seen = now            # 감시 스레드가 마지막으로 돈 때
        self.frozen: list[tuple[float, float]] = []   # (끝난 때, 길이): 감시 스레드까지 멈춘 구간 = PC 전체가 멈춤
        self.stalls = 0                   # 루프만 멈춘 횟수 (프로그램 안의 무거운 작업)
        self.max_lag = 0.0                # 마지막으로 물어본 뒤 가장 길었던 루프 지연 (20초 안 되는 짧은 멈춤도 보이게, core/vitals.py)
        self.last_where = ""
        self._loop = None
        self._tid: int | None = None
        self._stop = threading.Event()
        self._dumped = False
        self._t0 = now
        self._th: threading.Thread | None = None

    # ------------------------------------------------------------------ 수명
    def start(self, loop) -> None:
        """루프가 도는 스레드에서 부른다."""
        if self._th is not None:
            return
        self._loop, self._tid = loop, threading.get_ident()
        self.loop_seen = self.thread_seen = time.time()
        self._beat()
        self._th = threading.Thread(target=self._run, name="loop-watch", daemon=True)
        self._th.start()

    def stop(self) -> None:
        self._stop.set()

    def _beat(self) -> None:
        self.loop_seen = time.time()
        if not self._stop.is_set():
            try:
                self._loop.call_later(self.period, self._beat)
            except RuntimeError:          # 루프가 닫힘
                self._stop.set()

    # ------------------------------------------------------------------ 감시
    def where(self) -> str:
        """루프 스레드가 지금 실행 중인 코드 위치 (안쪽부터 몇 단계)."""
        fr = sys._current_frames().get(self._tid) if self._tid is not None else None
        if fr is None:
            return "알 수 없음"
        out = []
        for f in reversed(traceback.extract_stack(fr)[-7:]):
            name = os.path.basename(f.filename)
            if name in ("base_events.py", "events.py", "runners.py", "threading.py", "selectors.py", "windows_events.py",
                        "proactor_events.py", "selector_events.py"):
                continue
            out.append(f"{name}:{f.lineno} {f.name}")
        return " ← ".join(out) or "알 수 없음"

    def step(self, now: float | None = None) -> None:
        """감시 한 번 (스레드가 period 마다 부른다. 테스트에서는 직접 부름)."""
        now = time.time() if now is None else now
        own = now - self.thread_seen
        self.thread_seen = now
        if own > max(10.0, self.period * 10):
            # 이 스레드도 그동안 못 돌았다 → 프로그램이 아니라 PC 전체가 멈춘 것 (절전·최대 절전). 루프 탓으로 세지 않는다.
            # 드물게 한 계산이 프로그램 전체(다른 스레드까지)를 붙잡은 경우도 이렇게 보이므로, 풀린 직후의 루프 위치를 남겨 둔다
            self.frozen.append((now, own))
            del self.frozen[:-20]
            self.loop_seen += own
            if len(self.frozen) <= self.max_logs:
                log.info("감시 스레드가 %d초 동안 돌지 못했습니다 (PC 절전, 또는 한 계산이 프로그램 전체를 붙잡음). 풀린 직후 루프 위치: %s",
                         int(own), self.where())
            return
        if own < 0:                       # 시계가 뒤로 맞춰짐 (시간 동기화): 이번 판은 건너뜀
            self.loop_seen = now
            return
        lag = now - self.loop_seen
        if lag > self.max_lag:
            self.max_lag = lag
        if lag >= self.warn_s and not self._dumped:
            self._dumped = True
            self.stalls += 1
            self._t0 = self.loop_seen
            self.last_where = self.where()
            if self.stalls <= self.max_logs:
                log.warning("프로그램이 %d초째 멈춰 있습니다 (그동안 화면·텔레그램·시세 처리가 서지 않게 고쳐야 함). "
                            "멈춘 곳: %s", int(lag), self.last_where)
        elif self._dumped and lag < self.period * 3:
            self._dumped = False
            if self.stalls <= self.max_logs:
                log.warning("프로그램이 약 %d초 멈췄다가 다시 돕니다 (멈춘 곳: %s)", int(now - self._t0), self.last_where)

    def take_max_lag(self) -> float:
        """마지막으로 물어본 뒤 가장 길었던 루프 지연(초, 맥박 간격을 뺀 값)을 돌려주고 다시 0 부터 잰다."""
        v, self.max_lag = self.max_lag, 0.0
        return max(0.0, v - self.period)

    def _run(self) -> None:
        while not self._stop.wait(self.period):
            try:
                self.step()
            except Exception:  # noqa: BLE001 — 감시가 죽어도 프로그램은 그대로
                log.debug("루프 감시 오류", exc_info=True)

    def was_frozen(self, seconds: float, now: float | None = None) -> bool:
        """방금 seconds 초쯤 시간이 건너뛴 것이 PC 전체가 멈춘 것(절전)이었나. 아니면 프로그램 안에서 루프만 멈춘 것."""
        now = time.time() if now is None else now
        if now - self.thread_seen >= max(10.0, seconds * 0.5):
            return True                   # 감시 스레드가 아직 한 번도 못 돌았다 = 방금까지 PC 전체가 멈춰 있었다 (루프가 먼저 깨어난 경우)
        return any(now - t <= max(60.0, seconds) and g >= seconds * 0.5 for t, g in self.frozen)
