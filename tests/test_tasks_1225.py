"""뒤에서 돌리는 작업은 끝날 때까지 붙잡아 둔다 (12-25, core/tasks.py).

asyncio 는 작업을 약하게만 붙잡아, 결과를 담아 두지 않은 작업은 끝나기 전에 사라질 수 있다 (파이썬 문서의 경고).
손절·청산 주문도 그렇게 던지고 있었다."""
import ast
import asyncio
import gc
import logging
from pathlib import Path

from core import tasks
from core.tasks import spawn

ROOT = Path(__file__).resolve().parent.parent


async def test_spawn_keeps_task_alive_until_done():
    done = []

    async def work():
        fut = asyncio.get_running_loop().create_future()     # 이 작업 말고는 아무도 붙잡지 않는 기다림
        asyncio.get_running_loop().call_later(0.05, lambda: None)
        try:
            await asyncio.wait_for(asyncio.shield(fut), 0.05)
        except asyncio.TimeoutError:
            pass
        done.append(1)

    n0 = tasks.pending()
    spawn(work())                                             # 결과를 어디에도 담지 않는다
    assert tasks.pending() == n0 + 1
    gc.collect()
    await asyncio.sleep(0.15)
    gc.collect()
    assert done == [1] and tasks.pending() == n0             # 끝까지 돌았고, 끝난 뒤에는 놓아 준다


async def test_spawn_logs_error_right_away(caplog):
    async def boom():
        raise ValueError("주문 실패")

    with caplog.at_level(logging.DEBUG, logger="tasks"):
        spawn(boom())
        await asyncio.sleep(0.02)
    recs = [r for r in caplog.records if r.name == "tasks"]
    assert len(recs) == 1 and recs[0].levelno == logging.ERROR
    assert "boom" in recs[0].getMessage() and "주문 실패" in str(recs[0].exc_info[1])


async def test_spawn_is_quiet_for_cancel_and_closing_connection(caplog):
    class ConnectionResetError_(Exception):
        pass
    ConnectionResetError_.__name__ = "ClientConnectionResetError"

    async def closing():
        raise ConnectionResetError_("Cannot write to closing transport")

    async def slow():
        await asyncio.sleep(10)

    with caplog.at_level(logging.INFO, logger="tasks"):
        spawn(closing())
        t = spawn(slow())
        await asyncio.sleep(0.01)
        t.cancel()
        await asyncio.sleep(0.01)
    assert [r for r in caplog.records if r.name == "tasks" and r.levelno >= logging.WARNING] == []
    assert t.cancelled()


async def test_spawn_returns_awaitable_task():
    async def val():
        return 7
    assert await spawn(val()) == 7


def test_no_dangling_tasks_in_app_code():
    """앱 코드에서 asyncio.ensure_future / create_task 의 결과를 버리는 곳은 없어야 한다 (spawn 을 쓴다)."""
    skip = {"tests", "research", "tools", "build", "dist", "installer", "assets", "data", "__pycache__"}
    bad = []
    for p in sorted(ROOT.rglob("*.py")):
        rel = p.relative_to(ROOT).parts
        if any(x in skip or x.startswith(".") for x in rel[:-1]):
            continue
        tree = ast.parse(p.read_text(encoding="utf-8"))
        for n in ast.walk(tree):
            if isinstance(n, ast.Expr) and isinstance(n.value, ast.Call) and isinstance(n.value.func, ast.Attribute) \
                    and n.value.func.attr in ("ensure_future", "create_task"):
                bad.append(f"{'/'.join(rel)}:{n.lineno}")
    assert bad == []
