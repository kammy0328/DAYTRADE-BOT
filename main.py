"""단타봇 실행 진입점.

  python main.py                 # .env 의 BOT_MODE (기본 demo)
  python main.py --mode paper    # 토스 실시간 시세 + 가상 체결
  python main.py --mode live     # 실거래 (UI 에서 '실거래 시작'을 눌러야 주문 시작)
  python main.py --browser       # 전용 창 대신 기본 브라우저로 열기
  python main.py --headless      # UI 창 없이 (서버만)

전용 창은 pywebview(Windows: Edge WebView2)를 사용한다. 비동기 엔진은 별도 스레드의 asyncio 루프에서 돈다.
SIGINT/SIGTERM 또는 창 닫기 → 진입 주문 취소, 상태 저장, 연결 종료 (Graceful Shutdown).
"""
from __future__ import annotations

import argparse
import asyncio
import logging
import logging.handlers
import signal
import sys
import threading
import webbrowser
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

from config.settings import DATA_DIR, load_settings  # noqa: E402
from engine import Engine  # noqa: E402
from ui.server import UIServer  # noqa: E402


class _Redact(logging.Filter):
    """로그에 비밀정보가 평문으로 남지 않도록 마스킹."""

    def __init__(self, secrets: list[str]):
        super().__init__()
        self.secrets = [s for s in secrets if s and len(s) >= 6]

    def filter(self, record: logging.LogRecord) -> bool:
        msg = record.getMessage()
        for s in self.secrets:
            if s in msg:
                msg = msg.replace(s, s[:3] + "***")
                record.msg, record.args = msg, ()
        return True


def setup_logging(settings) -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    fmt = logging.Formatter("%(asctime)s %(levelname)-7s %(name)s: %(message)s")
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    fh = logging.handlers.TimedRotatingFileHandler(DATA_DIR / "bot.log", when="midnight", backupCount=30,
                                                   encoding="utf-8")
    fh.setFormatter(fmt)
    sh = logging.StreamHandler()
    sh.setFormatter(fmt)
    red = _Redact([settings.secrets.client_id, settings.secrets.client_secret,
                   settings.secrets.telegram_bot_token])
    for h in (fh, sh):
        h.addFilter(red)
        root.addHandler(h)
    logging.getLogger("aiohttp.access").setLevel(logging.WARNING)


class Runner:
    def __init__(self, args):
        self.args = args
        self.settings = load_settings(args.mode)
        if args.port:
            self.settings.ui_port = args.port
        if args.speed:
            self.settings.demo_speed = args.speed
        setup_logging(self.settings)
        self.loop = asyncio.new_event_loop()
        self.engine: Engine | None = None
        self.ui: UIServer | None = None
        self.ready = threading.Event()
        self.stopped = threading.Event()

    async def _main(self) -> None:
        self.engine = Engine(self.settings)
        self.ui = UIServer(self.engine, port=self.settings.ui_port)
        await self.ui.start()
        await self.engine.start()
        self.ready.set()
        self._stop_evt = asyncio.Event()
        await self._stop_evt.wait()
        await self.engine.stop()
        await self.ui.stop()

    def _thread(self) -> None:
        asyncio.set_event_loop(self.loop)
        try:
            self.loop.run_until_complete(self._main())
        except Exception:
            logging.exception("엔진 오류로 종료")
            self.ready.set()
        finally:
            self.stopped.set()

    def request_stop(self) -> None:
        if hasattr(self, "_stop_evt"):
            self.loop.call_soon_threadsafe(self._stop_evt.set)

    def run(self) -> None:
        t = threading.Thread(target=self._thread, name="engine", daemon=True)
        t.start()
        self.ready.wait(30)
        if self.ui is None:
            print("엔진을 시작하지 못했습니다. data/bot.log 를 확인하세요.")
            return
        url = self.ui.url
        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                signal.signal(sig, lambda *_: self.request_stop())
            except (ValueError, OSError):
                pass
        if self.args.headless:
            print(f"UI: {url}")
            self._wait()
        elif self.args.browser:
            webbrowser.open(url)
            self._wait()
        else:
            try:
                import webview  # pywebview
            except ImportError:
                print("pywebview 가 없어 기본 브라우저로 엽니다. (pip install pywebview)")
                webbrowser.open(url)
                self._wait()
                return
            title = {"demo": "단타봇 · 데모", "paper": "단타봇 · 페이퍼", "live": "단타봇 · 실거래"}[self.settings.mode]
            win = webview.create_window(title, url, width=1480, height=920, min_size=(1100, 720),
                                        background_color="#000000", text_select=True)
            win.events.closed += self.request_stop
            webview.start(private_mode=False)
            self.request_stop()
        self.stopped.wait(15)

    def _wait(self) -> None:
        try:
            while not self.stopped.wait(0.5):
                pass
        except KeyboardInterrupt:
            self.request_stop()


def main() -> None:
    ap = argparse.ArgumentParser(description="토스증권 단타 자동매매")
    ap.add_argument("--mode", choices=["demo", "paper", "live"], default=None)
    ap.add_argument("--browser", action="store_true", help="기본 브라우저로 UI 열기")
    ap.add_argument("--headless", action="store_true", help="UI 창 없이 실행")
    ap.add_argument("--port", type=int, default=None)
    ap.add_argument("--speed", type=float, default=None, help="데모 시계 배속 (기본 6)")
    Runner(ap.parse_args()).run()


if __name__ == "__main__":
    main()
