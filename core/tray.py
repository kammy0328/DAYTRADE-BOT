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
        self._lock = threading.Lock()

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
        """트레이 아이콘을 띄운다 (이미 떠 있으면 그대로). 실패하면 False, 이유는 error."""
        with self._lock:
            if self.icon is not None:
                self.refresh()
                return True
            try:
                import pystray
                menu = pystray.Menu(
                    pystray.MenuItem("열기", lambda *_: self._safe(self.on_open), default=True),
                    pystray.Menu.SEPARATOR,
                    pystray.MenuItem("종료", lambda *_: self._safe(self.on_quit)))
                self.icon = pystray.Icon("daytrade_bot", self._image(), self._tip(), menu)
                self.icon.run_detached()
                return True
            except Exception as e:  # noqa: BLE001
                self.icon = None
                self.error = f"트레이 아이콘을 만들지 못했습니다 ({type(e).__name__})"
                log.warning("%s: %r", self.error, e)
                return False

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
        """Windows 알림 (트레이로 숨겼다는 안내 등). 안 되면 조용히 넘어간다."""
        ic = self.icon
        if ic is None:
            return
        try:
            ic.notify(msg, title or self.title)
        except Exception:  # noqa: BLE001
            pass

    def hide(self) -> None:
        """트레이 아이콘을 없앤다 (창을 다시 보였을 때·종료할 때)."""
        with self._lock:
            ic, self.icon = self.icon, None
        if ic is not None:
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
