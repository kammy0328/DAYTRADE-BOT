"""뒤에서 돌리는 작업 만들기 (결과를 기다리지 않고 던져 두는 것).

asyncio 는 만든 작업(Task)을 약하게만 붙잡는다. 결과를 어디에도 담아 두지 않은 작업은 끝나기 전에 사라질 수 있다고
파이썬 문서가 경고한다 (asyncio.create_task: "Save a reference to the result of this function, to avoid a task
disappearing mid-execution"). 12-25 점검: 손절·시간 청산·장 마감 청산·시장가 바꿔 내기 같은 주문도 이렇게 던지고 있었다
(30곳). 실제로 사라진 기록은 없지만, 사라져도 아무 흔적이 남지 않는 종류라 끝날 때까지 여기서 붙잡아 둔다.

오류로 끝나면 그 자리에서 기록한다. 예전에는 작업이 치워질 때에야 'Task exception was never retrieved' 로 남아
언제 난 오류인지 알기 어려웠다.
"""
from __future__ import annotations

import asyncio
import logging

log = logging.getLogger("tasks")

_BG: set[asyncio.Future] = set()
# 종료·재연결 중 닫히는 연결에 쓰려다 난 오류는 정상 (main._loop_errors 와 같은 기준)
QUIET = ("ClientConnectionResetError", "ConnectionResetError")


def _name(t) -> str:
    try:
        co = t.get_coro()
        return getattr(co, "__qualname__", "") or getattr(co, "__name__", "") or "작업"
    except Exception:  # noqa: BLE001
        return "작업"


def _done(t) -> None:
    _BG.discard(t)
    if t.cancelled():
        return
    try:
        exc = t.exception()
    except asyncio.CancelledError:
        return
    if exc is None:
        return
    if type(exc).__name__ in QUIET or "closing transport" in str(exc):
        log.debug("연결 종료 중 오류 무시 (%s): %r", _name(t), exc)
        return
    log.error("뒤에서 돌던 작업이 오류로 끝났습니다 (%s)", _name(t), exc_info=exc)


def spawn(coro) -> asyncio.Future:
    """작업을 만들어 뒤에서 돌린다. 끝날 때까지 붙잡아 두고, 오류로 끝나면 기록한다. (asyncio.ensure_future 대신 쓴다)"""
    t = asyncio.ensure_future(coro)
    _BG.add(t)
    t.add_done_callback(_done)
    return t


def pending() -> int:
    """지금 뒤에서 돌고 있는 작업 수."""
    return len(_BG)
