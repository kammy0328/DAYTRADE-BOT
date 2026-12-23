"""윈도우 알림 영역(트레이) 아이콘 (12-11 요청): 창을 숨겨도 프로그램은 계속 돈다.

- 트레이로 숨기기: 화면 위쪽 버튼 또는 닫기 확인창의 '트레이로 숨기기'
- 아이콘 두 번 클릭 · '열기': 창 다시 보이기
- '종료': 창을 보인 뒤 평소 닫기와 같은 확인 (자동 매매 중이면 확인창)
pystray(+Pillow) 가 없으면 쓰지 않는다 (개발 PC·테스트).
"""
from __future__ import annotations

import logging
import threading
from pathlib import Path

log = logging.getLogger("tray")


class Tray:
    def __init__(self, title: str, icon_path: Path, on_open, on_quit, status=None):
        self.title = title
        self.icon_path = Path(icon_path)
        self.on_open = on_open          # () -> None (창 보이기)
        self.on_quit = on_quit          # () -> None (평소 닫기 흐름)
        self.status = status            # () -> str (아이콘에 마우스를 올리면 보이는 한 줄)
        self.icon = None
        self.error = ""
        self._lock = threading.RLock()
        self._want = False                # 지금 보이고 싶은지 (아이콘이 준비되기 전에 바뀌어도 맞춰짐)
        self._ready: threading.Event | None = None

    @staticmethod
    def available() -> bool:
        try:
            import pystray  # noqa: F401
            from PIL import Image  # noqa: F401
            return True
        except Exception:  # noqa: BLE001
            return False

    def _image(self):
        from PIL import Image, ImageDraw
        try:
            return Image.open(self.icon_path).convert("RGBA").resize((64, 64))
        except Exception:  # noqa: BLE001
            img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))          # 아이콘 파일이 없으면 단순한 원
            ImageDraw.Draw(img).ellipse((6, 6, 58, 58), fill=(255, 92, 92, 255))
            return img

    def show(self) -> bool:
        """트레이 아이콘을 보인다. 아이콘은 앱이 켜져 있는 동안 하나만 만들어 두고 보이기·숨기기만 바꾼다.
        12-23: 트레이로 숨기기·다시 열기를 빠르게 반복하면 아이콘을 매번 새로 만들고 끄다가, 아직 준비 안 된 아이콘의
        stop 이 무시돼 유령 아이콘·끝나지 않는 스레드가 쌓였다 (충돌처럼 보임). 실패하면 False, 이유는 error."""
        with self._lock:
            self._want = True
            if self.icon is None:
                try:
                    import pystray
                    menu = pystray.Menu(
                        pystray.MenuItem("열기", lambda *_: self._safe(self.on_open), default=True),
                        pystray.Menu.SEPARATOR,
                        pystray.MenuItem("종료", lambda *_: self._safe(self.on_quit)))
                    self.icon = pystray.Icon("daytrade_bot", self._image(), self._tip(), menu)
                    self._ready = threading.Event()
                    self.icon.run_detached(setup=self._setup)
                except Exception as e:  # noqa: BLE001
                    self.icon = None
                    self.error = f"트레이 아이콘을 만들지 못했습니다 ({type(e).__name__})"
                    log.warning("%s: %r", self.error, e)
                    return False
                return True                       # 준비되면 _setup 이 지금 원하는 상태(보이기)로 맞춘다
            self.refresh()
            self._apply()
            return True

    def _setup(self, icon) -> None:
        """아이콘 스레드가 준비된 뒤 한 번: 그 사이 숨기기를 눌렀으면 숨긴 채로."""
        self._ready.set()
        with self._lock:
            self._apply()

    def _apply(self) -> None:
        ic = self.icon
        if ic is None or not getattr(self, "_ready", None) or not self._ready.is_set():
            return
        try:
            if ic.visible != self._want:
                ic.visible = self._want
        except Exception as e:  # noqa: BLE001
            log.debug("트레이 아이콘 보이기/숨기기 실패: %r", e)

    def wait_ready(self, timeout: float = 2.0) -> bool:
        ev = getattr(self, "_ready", None)
        return bool(ev and ev.wait(timeout))

    def _tip(self) -> str:
        try:
            s = self.status() if self.status else ""
        except Exception:  # noqa: BLE001
            s = ""
        return (f"{self.title} · {s}" if s else self.title)[:120]     # Windows 알림 영역 글자 수 한도 안

    def refresh(self) -> None:
        if self.icon is not None:
            try:
                self.icon.title = self._tip()
            except Exception:  # noqa: BLE001
                pass

    def notify(self, msg: str, title: str = "") -> None:
        """Windows 알림 (트레이로 숨겼다는 안내 등). 아이콘이 준비되기 전이면 잠깐 기다린다. 안 되면 조용히 넘어간다."""
        ic = self.icon
        if ic is None or not self.wait_ready(2.0):
            return
        try:
            ic.notify(msg, title or self.title)
        except Exception:  # noqa: BLE001
            pass

    def hide(self) -> None:
        """트레이 아이콘을 숨긴다 (창을 다시 보였을 때). 아이콘 자체는 남겨 두고 다음에 다시 보인다."""
        with self._lock:
            self._want = False
            self._apply()

    def stop(self) -> None:
        """앱을 끌 때 한 번: 아이콘을 없애고 아이콘 스레드를 끝낸다."""
        with self._lock:
            ic, self.icon, self._want = self.icon, None, False
        if ic is None:
            return
        ev = getattr(self, "_ready", None)
        if ev is not None:
            ev.wait(2.0)                          # 준비 전에 stop 하면 무시되므로 준비를 기다린다
        try:
            ic.visible = False
        except Exception:  # noqa: BLE001
            pass
        try:
            ic.stop()
        except Exception:  # noqa: BLE001
            pass

    @staticmethod
    def _safe(fn) -> None:
        try:
            fn()
        except Exception:  # noqa: BLE001
            log.warning("트레이 메뉴 처리 실패", exc_info=True)
