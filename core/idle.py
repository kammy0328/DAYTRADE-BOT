"""PC 를 마지막으로 만진 뒤 지난 시간 (Windows). 자동 업데이트가 사용 중인 화면 앞에 창을 띄우지 않게 하는 데 쓴다."""
from __future__ import annotations

import sys


def idle_seconds() -> float | None:
    """키보드·마우스 입력이 없던 시간(초). 알 수 없으면 None (Windows 가 아니거나 조회 실패)."""
    if sys.platform != "win32":
        return None
    try:
        import ctypes

        class LASTINPUTINFO(ctypes.Structure):
            _fields_ = [("cbSize", ctypes.c_uint), ("dwTime", ctypes.c_uint)]
        info = LASTINPUTINFO()
        info.cbSize = ctypes.sizeof(info)
        if not ctypes.windll.user32.GetLastInputInfo(ctypes.byref(info)):
            return None
        tick = ctypes.windll.kernel32.GetTickCount()
        return ((tick - info.dwTime) & 0xFFFFFFFF) / 1000.0      # 약 49일마다 한 바퀴 도는 값이라 차이를 32비트로 본다
    except Exception:  # noqa: BLE001
        return None
