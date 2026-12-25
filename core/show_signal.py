"""이미 켜져 있을 때 한 번 더 실행하면 켜져 있는 쪽의 창을 앞으로 가져온다 (12-25).

트레이(숨겨진 아이콘)에 넣어 둔 채 바탕화면 아이콘을 다시 누르면 "이미 실행 중입니다" 안내만 뜨고 창은 나오지 않았다.
트레이 아이콘을 찾기 어려우면 창을 다시 띄울 방법이 없었다 → 두 번째 실행이 작은 표시 파일을 남기고, 켜져 있는 쪽이
그 표시를 보면 지우고(받았다는 뜻) 창을 보여 준다. 두 번째 실행은 표시가 사라지면 조용히 끝난다.

네트워크 주소를 새로 열지 않고 파일 하나로만 주고받는다 (화면 주소의 접속 토큰 없이 창을 띄울 수 있게 하려는 것이 아니라,
'보여 달라'는 한 가지 일만 한다).
"""
from __future__ import annotations

import logging
import sys
import threading
import time
from pathlib import Path

log = logging.getLogger("show")

FLAG = "show.flag"
STALE_S = 20.0                   # 이보다 오래된 표시는 무시하고 지운다 (받을 쪽이 없던 때 남은 것)


def flag_path(base: Path | None = None) -> Path:
    if base is None:
        from core.updater import upd_dir
        base = upd_dir()
    return Path(base) / FLAG


def clear(base: Path | None = None) -> None:
    try:
        flag_path(base).unlink()
    except OSError:
        pass


def allow_foreground() -> None:
    """방금 사용자가 실행한 쪽(두 번째 실행)은 창을 앞으로 가져올 권한이 있다. 그 권한을 켜져 있는 쪽에 넘긴다 (Windows)."""
    if sys.platform != "win32":
        return
    try:
        import ctypes
        ctypes.windll.user32.AllowSetForegroundWindow(-1)        # ASFW_ANY
    except Exception:  # noqa: BLE001
        pass


def request(base: Path | None = None, wait_s: float = 2.0, step: float = 0.1, sleep=time.sleep) -> bool:
    """두 번째 실행 쪽: 표시를 남기고 켜져 있는 쪽이 받아 가기를 기다린다. 받아 갔으면 True (창이 떴다).
    못 받았으면 표시를 치우고 False (예전 버전이 켜져 있거나, 꺼지는 중이거나, 멈춰 있음)."""
    p = flag_path(base)
    allow_foreground()
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(str(time.time()), encoding="utf-8")
    except OSError:
        return False
    n = max(1, int(round(wait_s / max(step, 0.01))))
    for _ in range(n):
        sleep(step)
        if not p.exists():
            return True
    clear(base)
    return False


class Watcher:
    """켜져 있는 쪽: 표시가 생기는지 본다 (화면·매매 루프가 바쁘거나 멈춰도 창은 띄울 수 있게 따로 도는 스레드)."""

    def __init__(self, on_show, base: Path | None = None, period: float = 0.4, busy=None):
        self.on_show = on_show
        self.base = base
        self.period = period
        self.busy = busy or (lambda: False)      # True 면 받지 않는다 (업데이트로 꺼지는 중: 두 번째 실행이 대신 켜지게)
        self._stop = threading.Event()
        self._th: threading.Thread | None = None

    def step(self, now: float | None = None) -> bool:
        """한 번 확인. 표시를 받아 창을 보여 줬으면 True."""
        p = flag_path(self.base)
        try:
            at = float(p.read_text(encoding="utf-8"))
        except OSError:
            return False
        except ValueError:
            at = 0.0
        now = time.time() if now is None else now
        if not 0 <= now - at <= STALE_S:
            clear(self.base)
            return False
        try:
            if self.busy():
                return False
        except Exception:  # noqa: BLE001
            pass
        clear(self.base)                         # 먼저 받았다고 알린다 (두 번째 실행이 안내 창을 띄우지 않게)
        try:
            self.on_show()
        except Exception:  # noqa: BLE001
            log.warning("창을 앞으로 가져오지 못했습니다", exc_info=True)
        return True

    def start(self) -> None:
        if self._th is not None:
            return
        clear(self.base)                         # 켜지기 전에 남아 있던 표시는 지금 것이 아니다
        self._th = threading.Thread(target=self._run, name="show-watch", daemon=True)
        self._th.start()

    def _run(self) -> None:
        while not self._stop.wait(self.period):
            try:
                self.step()
            except Exception:  # noqa: BLE001
                log.debug("표시 확인 실패", exc_info=True)

    def stop(self, wait: float = 0.0) -> None:
        """그만 본다. wait > 0 이면 보던 일이 끝날 때까지 그만큼 기다린다."""
        self._stop.set()
        th = self._th
        if wait > 0 and th is not None and th is not threading.current_thread():
            th.join(wait)


def second_launch(port: int, tray: bool, running, notify, ask=request, sleep=time.sleep, tries: int = 10,
                  clear_flag=clear) -> bool:
    """이미 켜진 단타봇이 있을 때 두 번째 실행이 할 일. True 면 이 실행은 여기서 끝낸다.

    - 켜져 있는 쪽이 창을 띄워 주면 조용히 끝 (안내 창 없음)
    - 업데이트 직후처럼 이전 실행이 곧 꺼지는 경우를 위해 tries 초까지 기다려 보고, 꺼지면 False (이 실행이 켜진다)
    - Windows 자동 실행(--tray)으로 겹쳐 켜진 것이면 창을 건드리지 않고 조용히 끝
    - 끝까지 못 받으면 안내 창 (예전 버전이 켜져 있을 때)
    """
    for i in range(tries):
        if not running(port):
            if i:
                clear_flag()                     # 못 받은 표시가 남아 있지 않게 (이제 이 실행이 켜진다)
            return False
        if not tray and i in (0, tries // 2) and ask():
            return True
        sleep(1)
    if not tray:
        notify()
    return True
