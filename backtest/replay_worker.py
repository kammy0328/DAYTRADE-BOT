"""리플레이(자동 판단·조합 탐색 계산)를 다른 프로세스에서 돌린다 (12-26).

왜
- 메모리: 계산이 끝나고 작업 프로세스가 꺼지면 쓰던 메모리가 통째로 운영체제로 돌아간다. 본 프로그램은 가볍게 남는다.
- CPU: 예전에는 같은 프로세스의 다른 스레드에서 돌아 파이썬 GIL 을 실시간 매매·화면과 나눠 썼다. 이제 다투지 않는다.
- 필요하면 바로 끌 수 있다 (PC 메모리가 모자랄 때, 프로그램을 끌 때).

어떻게
- 부모(본 프로그램)가 인증 키가 걸린 로컬 파이프를 열고, 같은 실행 파일을 '--replay-worker' 로 띄운다. 주소·키는 환경 변수로 준다.
- 부모가 시세 묶음(자리만: 캐시 DB 경로·날짜·유니버스 등, backtest/barstore.py)을 한 번 넘기고, 그 뒤로는 '이 설정으로 이 날 하루'를 하나씩 시킨다.
  하루씩 시키므로 날 사이에 멈추기(다른 시장 장중, 탐색 중단)는 예전과 같은 자리에서 부모가 한다.
- 작업 프로세스는 부모가 사라지면(연결 끊김) 스스로 끝나고, 15분 동안 일이 없어도 끝난다.
- 띄우지 못하거나 응답이 없으면 예전 방식(같은 프로세스의 스레드)으로 계산한다 (auto_tune._replay_blocking).

결과는 같은 코드(run_replay)가 같은 자료를 읽어 만든다. tests/test_replay_worker_1226.py 가 두 방식의 결과가 같은지 본다.
"""
from __future__ import annotations

import os
import subprocess
import sys
import threading
import time
from pathlib import Path

ENV_ADDR, ENV_KEY = "DAYTRADE_REPLAY_ADDR", "DAYTRADE_REPLAY_KEY"
FLAG = "--replay-worker"
IDLE_EXIT_S = 900            # 일이 이만큼 없으면 작업 프로세스가 스스로 끝난다
START_TIMEOUT_S = 90.0       # 띄워서 붙을 때까지 (설치본은 실행 파일을 푸는 데 몇 초 걸린다)
DAY_TIMEOUT_S = 900.0        # 하루 계산 (보통 몇 초. PC 가 바쁠 때를 넉넉히 본다)


class ReplayStopped(Exception):
    """12-31: 계산 도중 시세 묶음을 내려놓음 (업데이트·종료로 작업이 취소됨) → 이 리플레이는 멈춘다. 결과를 받을 쪽이 이미 없다.
    작업 프로세스 실패(WorkerError)가 아니라서 본 프로세스에서 다시 계산하지 않는다."""


class WorkerError(RuntimeError):
    """작업 프로세스를 못 띄웠거나, 응답이 없거나, 그 안에서 계산이 실패함."""


# ---------------------------------------------------------------------------------------------- 작업 프로세스 쪽
def _one_day(market: str, ov: dict, lane: str, ds, day) -> dict:
    import asyncio

    from backtest.market_replay import run_replay
    from backtest.walkforward import make_settings

    async def go():
        r = await run_replay(lambda: make_settings(market, ov, lane=lane), ds, [day], progress=lambda *_: None)
        x = r["per_day"][0]
        return {"day": x["day"], "ret": x["net_pct"], "trades": x.get("trades"), "slip": x.get("slip"), "syms": x.get("syms")}
    return asyncio.run(go())


def _memory_mb() -> float | None:
    """이 작업 프로세스가 지금 쓰는 메모리. 부모가 받아 두었다가 끌 때 기록에 남긴다 (본 프로그램의 '프로그램 상태' 줄에는 안 잡히므로)."""
    try:
        from core.vitals import memory_mb
        return memory_mb()
    except Exception:  # noqa: BLE001
        return None


def _lower_priority() -> None:
    if sys.platform != "win32":
        return
    try:
        import ctypes
        k = ctypes.windll.kernel32
        k.SetPriorityClass(k.GetCurrentProcess(), 0x00004000)          # BELOW_NORMAL_PRIORITY_CLASS
    except Exception:  # noqa: BLE001
        pass


def serve() -> int:
    """작업 프로세스 본체. 끝낼 때의 코드: 0 정상, 2 주소·키 없음, 3 부모에 붙지 못함."""
    import logging
    import traceback
    from multiprocessing.connection import Client
    addr, key = os.environ.get(ENV_ADDR), os.environ.get(ENV_KEY)
    if not addr or not key:
        return 2
    logging.disable(logging.CRITICAL)                 # 가상 매매 기록은 어디에도 남기지 않는다 (실패는 응답으로 알린다)
    _lower_priority()
    try:
        conn = Client(addr, authkey=bytes.fromhex(key))
    except Exception:  # noqa: BLE001
        return 3
    ds = None
    try:
        while True:
            try:
                if not conn.poll(IDLE_EXIT_S):
                    break
                msg = conn.recv()
            except (EOFError, OSError):
                break                                  # 부모가 사라짐
            op = msg.get("op") if isinstance(msg, dict) else None
            try:
                if op == "ping":
                    conn.send({"ok": True, "pid": os.getpid()})
                elif op == "init":
                    if ds is not None and hasattr(ds, "close"):
                        ds.close()
                    ds = msg["ds"]
                    conn.send({"ok": True})
                elif op == "day":
                    if ds is None:
                        conn.send({"ok": False, "err": "시세 묶음을 받지 못했습니다"})
                        continue
                    try:
                        res = _one_day(msg["market"], msg["ov"], msg.get("lane", ""), ds, msg["day"])
                        conn.send({"ok": True, "res": res, "mem": _memory_mb()})
                    except Exception as e:  # noqa: BLE001
                        conn.send({"ok": False, "err": f"{type(e).__name__}: {e}"[:300], "tb": traceback.format_exc()[-1500:]})
                elif op == "bye":
                    break
                else:
                    conn.send({"ok": False, "err": f"모르는 요청 {op!r}"})
            except (EOFError, OSError, BrokenPipeError):
                break
    finally:
        try:
            if ds is not None and hasattr(ds, "close"):
                ds.close()
        finally:
            conn.close()
    return 0


# ---------------------------------------------------------------------------------------------- 부모 쪽
def command() -> list[str]:
    """작업 프로세스를 띄우는 명령. 설치본은 실행 파일 자신, 소스로 돌릴 때는 파이썬 + main.py."""
    if getattr(sys, "frozen", False):
        return [sys.executable, FLAG]
    return [sys.executable, str(Path(__file__).resolve().parent.parent / "main.py"), FLAG]


def enabled() -> bool:
    """별도 프로세스를 쓸까. 설치본에서는 기본으로 쓴다. DAYTRADE_REPLAY_PROCESS=0/1 로 끄고 켤 수 있다."""
    v = os.environ.get("DAYTRADE_REPLAY_PROCESS", "").strip()
    if v in ("0", "1"):
        return v == "1"
    return bool(getattr(sys, "frozen", False))


class ReplayWorker:
    """작업 프로세스 하나. 한 번에 한 요청만 (스레드 여러 개가 같이 써도 차례로)."""

    def __init__(self, cmd: list[str] | None = None, start_timeout: float = START_TIMEOUT_S):
        self.cmd = cmd or command()
        self.start_timeout = start_timeout
        self.proc: subprocess.Popen | None = None
        self.conn = None
        self._lock = threading.RLock()
        self._listener = None
        self._addr_file: str | None = None
        self.days_done = 0
        self.mem_max = 0.0             # 작업 프로세스가 알려 온 메모리(MB)의 최댓값

    # -- 띄우기
    def start(self) -> "ReplayWorker":
        import secrets
        from multiprocessing.connection import Listener
        with self._lock:
            if self.alive():
                return self
            key = secrets.token_bytes(32)
            if sys.platform == "win32":
                addr = rf"\\.\pipe\daytrade-replay-{os.getpid()}-{secrets.token_hex(6)}"
            else:
                import tempfile
                addr = os.path.join(tempfile.gettempdir(), f"daytrade-replay-{os.getpid()}-{secrets.token_hex(6)}.sock")
                self._addr_file = addr
            try:
                self._listener = Listener(addr, authkey=key)
                env = dict(os.environ)
                env[ENV_ADDR], env[ENV_KEY] = addr, key.hex()
                flags = 0x08000000 | 0x00004000 if sys.platform == "win32" else 0     # 창 없이 · 낮음 이상 우선순위
                self.proc = subprocess.Popen(self.cmd, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                             stderr=subprocess.DEVNULL, creationflags=flags)
                box: dict = {}

                def accept():
                    try:
                        box["conn"] = self._listener.accept()
                    except Exception as e:  # noqa: BLE001
                        box["err"] = e
                th = threading.Thread(target=accept, name="replay-accept", daemon=True)
                th.start()
                t0 = time.monotonic()
                while th.is_alive() and time.monotonic() - t0 < self.start_timeout:
                    if self.proc.poll() is not None:
                        break                           # 붙기 전에 꺼짐
                    th.join(0.2)
                if "conn" not in box:
                    why = (f"작업 프로세스가 바로 꺼짐 (코드 {self.proc.returncode})" if self.proc.poll() is not None
                           else f"{self.start_timeout:.0f}초 안에 붙지 않음" if "err" not in box else f"연결 실패 {box['err']!r}")
                    raise WorkerError(why)
                self.conn = box["conn"]
                return self
            except WorkerError:
                self._kill()
                raise
            except Exception as e:  # noqa: BLE001
                self._kill()
                raise WorkerError(f"작업 프로세스를 띄우지 못함: {type(e).__name__}: {e}") from e

    def alive(self) -> bool:
        return self.proc is not None and self.proc.poll() is None and self.conn is not None

    # -- 주고받기
    def _ask(self, msg: dict, timeout: float) -> dict:
        with self._lock:
            if not self.alive():
                raise WorkerError("작업 프로세스가 꺼져 있음")
            try:
                self.conn.send(msg)
                t0 = time.monotonic()
                while not self.conn.poll(0.5):
                    if self.proc.poll() is not None:
                        raise WorkerError(f"계산 중에 작업 프로세스가 꺼짐 (코드 {self.proc.returncode})")
                    if time.monotonic() - t0 > timeout:
                        raise WorkerError(f"{timeout:.0f}초 동안 응답 없음")
                r = self.conn.recv()
            except WorkerError:
                self._kill()
                raise
            except (EOFError, OSError) as e:
                self._kill()
                raise WorkerError(f"작업 프로세스와 연결이 끊김: {type(e).__name__}") from e
            if not isinstance(r, dict) or not r.get("ok"):
                raise WorkerError(str((r or {}).get("err") or "알 수 없는 실패") if isinstance(r, dict) else "이상한 응답")
            return r

    def ping(self, timeout: float = 30.0) -> int:
        return int(self._ask({"op": "ping"}, timeout)["pid"])

    def init(self, ds, timeout: float = 120.0) -> None:
        self._ask({"op": "init", "ds": ds}, timeout)

    def day(self, market: str, ov: dict, lane: str, day, timeout: float = DAY_TIMEOUT_S) -> dict:
        r = self._ask({"op": "day", "market": market, "ov": ov, "lane": lane, "day": day}, timeout)
        self.days_done += 1
        if r.get("mem"):
            self.mem_max = max(self.mem_max, float(r["mem"]))
        return r["res"]

    # -- 끄기
    def _kill(self) -> None:
        for step in ("conn", "listener", "proc"):
            try:
                if step == "conn" and self.conn is not None:
                    self.conn.close()
                elif step == "listener" and self._listener is not None:
                    self._listener.close()
                elif step == "proc" and self.proc is not None and self.proc.poll() is None:
                    self.proc.kill()
                    self.proc.wait(5)
            except Exception:  # noqa: BLE001
                pass
        self.conn = self._listener = None
        if self._addr_file:
            try:
                os.unlink(self._addr_file)
            except OSError:
                pass
            self._addr_file = None

    def close(self, wait: float = 3.0) -> None:
        """조용히 끝내기: 끝내라고 알리고 잠깐 기다린 뒤, 안 꺼지면 끈다."""
        with self._lock:
            if self.proc is None:
                return
            try:
                if self.alive():
                    self.conn.send({"op": "bye"})
                    self.proc.wait(wait)
            except Exception:  # noqa: BLE001
                pass
            self._kill()
            self.proc = None


def ping_command(cmd: list[str], timeout: float = START_TIMEOUT_S) -> int:
    """빌드 검사용: 그 명령으로 작업 프로세스를 띄워 붙는지만 본다. 작업 프로세스의 pid 를 돌려준다 (실패하면 WorkerError)."""
    w = ReplayWorker(cmd, start_timeout=timeout)
    try:
        return w.start().ping()
    finally:
        w.close()
