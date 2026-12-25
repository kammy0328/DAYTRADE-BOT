"""프로그램 상태 한 줄 (메모리·스레드·작업 수·루프 지연): 오래 켜 둘 때 새는 것이 없는지 기록으로 본다 (12-25).

며칠씩 켜 두는 프로그램인데 메모리·작업 수가 늘고 있는지 볼 방법이 없었다 (PC 에 직접 붙어 볼 수 없다).
한 시간에 한 번 bot.log 에 한 줄을 남긴다: 매일 점검에서 어제·오늘 값을 견줘 본다.
"""
from __future__ import annotations

import asyncio
import sys
import threading


def memory_mb() -> float | None:
    """이 프로그램이 지금 쓰는 메모리(MB). 알 수 없으면 None."""
    try:
        if sys.platform == "win32":
            import ctypes
            from ctypes import wintypes

            class PMC(ctypes.Structure):
                _fields_ = [("cb", wintypes.DWORD), ("PageFaultCount", wintypes.DWORD),
                            ("PeakWorkingSetSize", ctypes.c_size_t), ("WorkingSetSize", ctypes.c_size_t),
                            ("QuotaPeakPagedPoolUsage", ctypes.c_size_t), ("QuotaPagedPoolUsage", ctypes.c_size_t),
                            ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t), ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                            ("PagefileUsage", ctypes.c_size_t), ("PeakPagefileUsage", ctypes.c_size_t)]
            k32 = ctypes.WinDLL("kernel32", use_last_error=True)
            psapi = ctypes.WinDLL("psapi", use_last_error=True)
            k32.GetCurrentProcess.restype = wintypes.HANDLE
            psapi.GetProcessMemoryInfo.argtypes = [wintypes.HANDLE, ctypes.POINTER(PMC), wintypes.DWORD]
            psapi.GetProcessMemoryInfo.restype = wintypes.BOOL
            c = PMC()
            c.cb = ctypes.sizeof(PMC)
            if not psapi.GetProcessMemoryInfo(k32.GetCurrentProcess(), ctypes.byref(c), c.cb):
                return None
            return c.WorkingSetSize / 1048576
        with open("/proc/self/statm", encoding="ascii") as f:
            pages = int(f.read().split()[1])
        import os
        return pages * os.sysconf("SC_PAGE_SIZE") / 1048576
    except Exception:  # noqa: BLE001
        return None


def handle_count() -> int | None:
    """열어 둔 핸들 수 (Windows). 파일·연결을 닫지 않고 쌓으면 늘어난다."""
    if sys.platform != "win32":
        return None
    try:
        import ctypes
        from ctypes import wintypes
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.GetCurrentProcess.restype = wintypes.HANDLE
        k32.GetProcessHandleCount.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
        k32.GetProcessHandleCount.restype = wintypes.BOOL
        n = wintypes.DWORD(0)
        if not k32.GetProcessHandleCount(k32.GetCurrentProcess(), ctypes.byref(n)):
            return None
        return int(n.value)
    except Exception:  # noqa: BLE001
        return None


TASKS_MANY = 300        # 작업이 이보다 많으면 어떤 작업이 많은지도 같이 적는다


def task_names(top: int = 4) -> list[tuple[str, int]]:
    """지금 살아 있는 작업을 하는 일(코루틴 이름)별로 센 것, 많은 순.
    12-26: PC 에서 켠 지 10분 만에 작업이 3,937개였는데(빌드 서버 데모는 200개대) 숫자만으로는 무엇인지 알 수 없었다."""
    from collections import Counter
    c: Counter = Counter()
    try:
        for t in asyncio.all_tasks():
            co = t.get_coro()
            c[getattr(co, "__qualname__", None) or type(co).__name__] += 1
    except RuntimeError:
        return []
    return c.most_common(top)


def snapshot(loop_watch=None) -> dict:
    """지금 상태. 루프 안에서 부른다 (작업 수는 지금 도는 루프 기준)."""
    from core import tasks
    try:
        n_tasks = len(asyncio.all_tasks())
    except RuntimeError:
        n_tasks = 0
    lag = loop_watch.take_max_lag() if loop_watch is not None and hasattr(loop_watch, "take_max_lag") else None
    return {"mem_mb": memory_mb(), "handles": handle_count(), "threads": threading.active_count(),
            "tasks": n_tasks, "bg": tasks.pending(), "lag_max": lag,
            "top": task_names() if n_tasks >= TASKS_MANY else [],
            "stalls": getattr(loop_watch, "stalls", None) if loop_watch is not None else None}


def line(s: dict) -> str:
    parts = []
    if s.get("mem_mb") is not None:
        parts.append(f"메모리 {s['mem_mb']:,.0f}MB")
    if s.get("handles") is not None:
        parts.append(f"핸들 {s['handles']:,}개")
    parts.append(f"스레드 {s.get('threads', 0)}개")
    parts.append(f"작업 {s.get('tasks', 0):,}개" + (f" (던져 둔 것 {s['bg']}개)" if s.get("bg") else ""))
    if s.get("top"):
        parts.append("많은 작업: " + ", ".join(f"{name} {n:,}개" for name, n in s["top"]))
    if s.get("lag_max") is not None:
        parts.append(f"루프 지연 최대 {s['lag_max']:.1f}초")
    if s.get("stalls"):
        parts.append(f"20초 넘게 멈춘 횟수 {s['stalls']}번 (켜진 뒤)")
    return "프로그램 상태: " + " · ".join(parts)
