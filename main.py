"""단타봇 실행 진입점.

  python main.py                 # .env 의 BOT_MODE (기본 demo)
  python main.py --mode paper    # 토스 실시간 시세 + 가상 체결
  python main.py --mode live     # 실거래 (UI 에서 '실거래 시작'을 눌러야 주문 시작)
  python main.py --browser       # 전용 창 대신 기본 브라우저로 열기
  python main.py --headless      # UI 창 없이 (서버만)
  python main.py --market kr     # 국내만 (기본: both = 국내 + 미국)

국내(09:00~15:30 KST)와 미국(현지 09:30~16:00 = KST 23:30~06:00, 서머타임 22:30~05:00)은 시간이 겹치지 않는다.
두 시장 엔진이 토스 클라이언트 하나(토큰 1개·WebSocket 1개)를 공유한다 — 토스는 클라이언트당 유효 토큰이 1개뿐이라
따로 만들면 서로의 토큰을 무효화한다.

전용 창은 pywebview(Windows: Edge WebView2)를 사용한다. 비동기 엔진은 별도 스레드의 asyncio 루프에서 돈다.
SIGINT/SIGTERM 또는 창 닫기 → 진입 주문 취소, 상태 저장, 연결 종료 (Graceful Shutdown).
"""
from __future__ import annotations

import argparse
import re
import asyncio
from types import SimpleNamespace
import contextvars
import logging
import logging.handlers
import signal
import sys
import threading
import time

INTEL_KEYS = ("anthropic_api_key", "dart_api_key", "naver_client_id", "naver_client_secret")
import webbrowser
from pathlib import Path
import json

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

from broker.toss_client import REQ_PRIO, TossClient  # noqa: E402
from config.settings import APP_DIR, DATA_DIR, ENV_PATH, USER_DIR, load_settings, set_env_value  # noqa: E402,F401
from core.alert_gate import AlertGate  # noqa: E402
from core.live_lock import CONFIRM as LOCK_CONFIRM, live_lock  # noqa: E402
from core.models import Purpose  # noqa: E402
from core.repeat_log import first_warn  # noqa: E402
from core.vault import Vault  # noqa: E402
from core.tasks import spawn  # noqa: E402
from engine import Engine, resume_mark  # noqa: E402
from ui.server import Gate, UIServer  # noqa: E402

def _live_locked() -> bool | None:
    """실거래 잠금이 걸려 있나. 알 수 없으면 None."""
    try:
        return bool(live_lock().on)
    except Exception:  # noqa: BLE001
        return None


# 텔레그램 매도 글에서 종목 이름으로 보지 않는 흔한 말 ('내 주식 다 팔아'가 이름에 '주식'이 든 종목 하나로 읽히지 않게)
_SELL_GENERIC = frozenset({"주식", "종목", "보유", "계좌", "포지션", "전체", "내꺼", "내거"})


class _Redact(logging.Filter):
    """로그에 비밀정보가 평문으로 남지 않도록 마스킹."""

    def __init__(self, secrets: list[str]):
        super().__init__()
        self.secrets = [s for s in secrets if s and len(s) >= 6]

    def add(self, secrets) -> None:
        self.secrets += [s for s in secrets if s and len(s) >= 6 and s not in self.secrets]

    def filter(self, record: logging.LogRecord) -> bool:
        msg = record.getMessage()
        for s in self.secrets:
            if s in msg:
                msg = msg.replace(s, s[:3] + "***")
                record.msg, record.args = msg, ()
        return True


REDACT = _Redact([])


class _QuietReplay(logging.Filter):
    """자동 판단 리플레이(별도 스레드)가 내는 가상 주문·체결 기록은 로그에 남기지 않는다 (경고 이상만).
    12-08: 리플레이 매매 수천 줄이 bot.log 에 섞여 실제 매매처럼 보이고 파일이 1.6MB 로 커졌다."""

    def filter(self, record: logging.LogRecord) -> bool:
        return record.levelno >= logging.WARNING or not str(record.threadName).startswith("replay")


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
    red = REDACT
    red.add([settings.secrets.client_id, settings.secrets.client_secret, settings.secrets.telegram_bot_token])
    for h in (fh, sh):
        h.addFilter(_QuietReplay())
        h.addFilter(red)
        root.addHandler(h)
    logging.getLogger("aiohttp.access").setLevel(logging.WARNING)
    # 12-23: 트레이를 여러 번 켰다 껐다 하다 기록 없이 꺼짐 → 원인을 남기도록
    #  - 파이썬 밖(창·트레이) 충돌: data/crash.log 에 마지막 스택 (faulthandler)
    #  - 처리 안 된 오류 (메인·다른 스레드): bot.log 에
    try:
        import faulthandler
        global _CRASH_FH
        _CRASH_FH = open(DATA_DIR / "crash.log", "a", encoding="utf-8")
        from datetime import datetime as _dt
        _CRASH_FH.write(f"\n--- 시작 {_dt.now().isoformat(timespec='seconds')} ---\n")
        _CRASH_FH.flush()
        faulthandler.enable(file=_CRASH_FH, all_threads=True)
    except Exception:  # noqa: BLE001
        pass
    lg = logging.getLogger("crash")
    sys.excepthook = lambda t, v, tb: lg.critical("처리 안 된 오류로 꺼짐", exc_info=(t, v, tb))
    threading.excepthook = lambda a: lg.error("스레드 %s 오류", getattr(a.thread, "name", "?"),
                                              exc_info=(a.exc_type, a.exc_value, a.exc_traceback))


_CRASH_FH = None


def webview2_available() -> bool:
    """Windows 에서 Edge WebView2 런타임이 설치돼 있는지 (레지스트리). Windows 가 아니면 True."""
    if sys.platform != "win32":
        return True
    try:
        import winreg
    except ImportError:
        return True
    key = r"Microsoft\EdgeUpdate\Clients\{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}"
    for root, base in ((winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node"), (winreg.HKEY_LOCAL_MACHINE, "SOFTWARE"),
                       (winreg.HKEY_CURRENT_USER, "Software")):
        try:
            with winreg.OpenKey(root, base + "\\" + key) as k:
                v, _ = winreg.QueryValueEx(k, "pv")
                if v and v != "0.0.0.0":
                    return True
        except OSError:
            continue
    return False


def notify_box(title: str, text: str) -> None:
    try:
        import ctypes
        ctypes.windll.user32.MessageBoxW(0, text, title, 0x40)
    except Exception:  # noqa: BLE001
        pass


def dark_titlebar(win, title: str = "") -> None:
    """Windows 10/11: 제목줄을 어두운 모드 + 검은색으로 (Windows 11 은 색 지정, 10 은 어두운 모드만)."""
    if sys.platform != "win32":
        return
    try:
        import ctypes
        from ctypes import wintypes
        hwnd = 0
        try:
            hwnd = int(win.native.Handle.ToInt64())
        except Exception:  # noqa: BLE001
            hwnd = ctypes.windll.user32.FindWindowW(None, title)
        if not hwnd:
            return
        dwm = ctypes.windll.dwmapi

        def put(attr: int, val: int) -> None:
            v = ctypes.c_int(val)
            dwm.DwmSetWindowAttribute(wintypes.HWND(hwnd), attr, ctypes.byref(v), ctypes.sizeof(v))
        put(20, 1)            # DWMWA_USE_IMMERSIVE_DARK_MODE
        put(19, 1)            # 예전 Windows 10 빌드
        put(35, 0x00000000)   # 제목줄 색 (COLORREF 0x00BBGGRR) = 검정
        put(36, 0x00E8E8E8)   # 제목 글자색
        put(34, 0x001F1F1F)   # 테두리색
    except Exception:  # noqa: BLE001
        pass



def _hwnd_of(win, title: str = "") -> int:
    import ctypes
    try:
        return int(win.native.Handle.ToInt64())
    except Exception:  # noqa: BLE001
        return ctypes.windll.user32.FindWindowW(None, title) if title else 0


def strip_caption(win, title: str = "") -> bool:
    """Windows: 제목줄(캡션)만 없애고 창 테두리는 남긴다. 화면 위쪽 막대가 제목줄 역할을 하고,
    가장자리 크기 조절·최대화 크기·Win+화살표 스냅은 Windows 기본 동작 그대로 (완전 프레임리스는 이게 깨졌다)."""
    if sys.platform != "win32":
        return False
    try:
        import ctypes
        u = ctypes.windll.user32
        hwnd = _hwnd_of(win, title)
        if not hwnd:
            return False
        GWL_STYLE, WS_CAPTION, WS_THICKFRAME = -16, 0x00C00000, 0x00040000
        WS_MINIMIZEBOX, WS_MAXIMIZEBOX, WS_SYSMENU = 0x00020000, 0x00010000, 0x00080000
        style = u.GetWindowLongW(hwnd, GWL_STYLE)
        style = (style & ~WS_CAPTION) | WS_THICKFRAME | WS_MINIMIZEBOX | WS_MAXIMIZEBOX | WS_SYSMENU
        u.SetWindowLongW(hwnd, GWL_STYLE, style)
        u.SetWindowPos(hwnd, 0, 0, 0, 0, 0, 0x0001 | 0x0002 | 0x0004 | 0x0020)   # NOSIZE|NOMOVE|NOZORDER|FRAMECHANGED
        return True
    except Exception:  # noqa: BLE001
        return False


def native_drag(win, title: str = "") -> None:
    """위쪽 막대를 끌 때: Windows 기본 창 이동 (스냅, 최대화 상태에서 끌면 원래 크기로 돌아가는 것 포함)."""
    if sys.platform != "win32":
        return
    try:
        import ctypes
        u = ctypes.windll.user32
        hwnd = _hwnd_of(win, title)
        if hwnd:
            u.ReleaseCapture()
            u.PostMessageW(hwnd, 0x0112, 0xF012, 0)      # WM_SYSCOMMAND, SC_DRAGMOVE
    except Exception:  # noqa: BLE001
        pass

class WindowApi:
    """화면 안 창 조절 버튼 (최소화·최대화·닫기·트레이) → 창 제어.
    12-11: 최대화 상태를 pywebview 이벤트로만 기억해서, 위쪽 막대를 끌어 원래 크기로 돌아오거나(스냅) 최소화했다 돌아오면
    아이콘과 실제 상태가 어긋났다 → Windows 에서는 매번 실제 창 상태(IsZoomed)를 읽고, 바꿀 때도 Windows 로 직접 바꾼다."""

    SW_HIDE, SW_SHOWNORMAL, SW_MAXIMIZE, SW_SHOW, SW_MINIMIZE, SW_RESTORE = 0, 1, 3, 5, 6, 9

    def __init__(self):
        self._win = None
        self._title = ""
        self._max = True         # Windows 가 아닐 때만 쓰는 추정 상태 (pywebview 이벤트로 갱신)

    def _u32(self):
        if sys.platform != "win32" or self._win is None:
            return None, 0
        import ctypes
        u = ctypes.windll.user32
        h = getattr(self, "_hwnd", 0)
        if not h or not u.IsWindow(h):
            h = self._hwnd = _hwnd_of(self._win, self._title)
        return (u, h) if h else (None, 0)

    @property
    def is_max(self) -> bool:
        u, h = self._u32()
        if u is not None:
            try:
                return bool(u.IsZoomed(h))
            except Exception:  # noqa: BLE001
                pass
        return self._max

    def drag(self):
        if self._win:
            native_drag(self._win, self._title)

    def _on_max(self, *_):
        self._max = True

    def _on_restore(self, *_):
        self._max = False

    def minimize(self):
        u, h = self._u32()
        if u is not None:
            u.ShowWindowAsync(h, self.SW_MINIMIZE)
        elif self._win:
            self._win.minimize()

    def toggle_maximize(self):
        """지금 실제 상태를 보고 반대로. 돌려주는 값은 바뀐 뒤 상태."""
        if not self._win:
            return False
        want = not self.is_max
        u, h = self._u32()
        if u is not None:
            u.ShowWindowAsync(h, self.SW_MAXIMIZE if want else self.SW_RESTORE)
        elif want:
            self._win.maximize()
        else:
            self._win.restore()
        self._max = want
        return want

    def hide(self) -> bool:
        """트레이로: Windows 창만 숨긴다 (pywebview hide 는 화면(WebView2)이 다시 보일 때 입력을 못 받는 일이 있었다)."""
        self._was_max = self.is_max
        u, h = self._u32()
        if u is not None:
            u.ShowWindowAsync(h, self.SW_HIDE)
            return True
        if self._win:
            self._win.hide()
            return True
        return False

    def show(self) -> None:
        """트레이에서 다시: 숨기기 전 크기(최대화 여부) 그대로 보이고 앞으로 가져와 바로 누를 수 있게."""
        u, h = self._u32()
        if u is not None:
            u.ShowWindowAsync(h, self.SW_MAXIMIZE if getattr(self, "_was_max", True) else self.SW_SHOWNORMAL)
            strip_caption(self._win, self._title)        # 제목줄 없는 모양 다시 확인 (끌기 영역이 어긋나지 않게)
            try:
                u.BringWindowToTop(h)
                u.SetForegroundWindow(h)
            except Exception:  # noqa: BLE001
                pass
            return
        if self._win:
            self._win.show()

    def front(self) -> None:
        """다른 창 뒤에 있거나 작업 표시줄에 내려가 있을 때 앞으로 (한 번 더 실행했을 때)."""
        u, h = self._u32()
        if u is not None:
            if u.IsIconic(h):
                u.ShowWindowAsync(h, self.SW_RESTORE)    # 내려 두기 전 크기(최대화 여부) 그대로 돌아온다
            try:
                u.BringWindowToTop(h)
                u.SetForegroundWindow(h)
            except Exception:  # noqa: BLE001
                pass
            return
        if self._win:
            self._win.restore()

    def close(self):
        if self._win:
            self._win.destroy()

    def open_url(self, url):
        """화면의 출처 링크를 기본 브라우저로 (프로그램 창 안에서 열리지 않게). http(s) 만."""
        u = str(url or "")
        if u.startswith(("https://", "http://")):
            webbrowser.open(u)
            return True
        return False


class KeepAwake:
    """Windows: 봇이 도는 동안 절전 모드로 들어가지 않게 한다 (화면은 꺼져도 됨)."""
    ES_CONTINUOUS, ES_SYSTEM_REQUIRED = 0x80000000, 0x00000001

    def on(self) -> None:
        if sys.platform == "win32":
            try:
                import ctypes
                ctypes.windll.kernel32.SetThreadExecutionState(self.ES_CONTINUOUS | self.ES_SYSTEM_REQUIRED)
            except Exception:  # noqa: BLE001
                pass

    def off(self) -> None:
        if sys.platform == "win32":
            try:
                import ctypes
                ctypes.windll.kernel32.SetThreadExecutionState(self.ES_CONTINUOUS)
            except Exception:  # noqa: BLE001
                pass


async def watch_sleep_resume(engines: dict, client, period: float = 5.0, gap: float = 60.0, watch=None) -> None:
    """시간이 크게 건너뛰면 (PC 절전·최대 절전에서 깨어남, 또는 프로그램이 오래 멈춤) 실시간 연결을 다시 맺고 잔고를 다시 맞춘다.
    watch(LoopWatch)가 있으면 둘을 구분해 적는다: 12-24 엔 절전이 아닌데도 'PC 가 멈췄다가 깨어남'으로만 찍혀 원인을 못 찾았다."""
    import time
    last = time.time()
    while True:
        await asyncio.sleep(period)
        now = time.time()
        jumped = now - last - period
        last = now
        if jumped < gap:
            continue
        if watch is None or watch.was_frozen(jumped):
            msg = f"PC 가 약 {int(jumped // 60)}분 멈췄다가 다시 깨어났습니다. 실시간 연결과 잔고를 다시 확인합니다."
        else:
            msg = (f"프로그램이 약 {int(jumped // 60)}분 멈췄다가 다시 돕니다 (PC 절전이 아니라 프로그램 안의 무거운 작업, "
                   f"멈춘 곳은 기록에 남김). 실시간 연결과 잔고를 다시 확인합니다.")
        logging.getLogger("main").warning(msg)
        if client is not None and hasattr(client, "force_reconnect"):
            client.force_reconnect("절전 복귀")
        for e in engines.values():
            e._alert("WAKE", msg)
            try:
                await e.rec.run()
            except Exception:  # noqa: BLE001
                pass


async def public_ip() -> str | None:
    """이 PC 의 공인 IP (못 알아내면 None)."""
    import aiohttp
    for url in ("https://api.ipify.org", "https://checkip.amazonaws.com"):
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=5)) as s:
                async with s.get(url) as r:
                    ip = (await r.text()).strip()
            if ip:
                return ip
        except Exception:
            continue
    return None


async def check_public_ip(allowed: str) -> str:
    """토스에 등록한 허용 IP 와 지금 PC 의 공인 IP 비교. 다르면 경고 문구 반환 (신규 진입 일시정지).
    로그에 IP 를 남기지 않는다."""
    if not allowed:
        return ""
    ip = await public_ip()
    if ip and ip != allowed.strip():
        return ("지금 공인 IP가 허용 IP와 다릅니다. 설정 > 토스 허용 IP 를 바꾸거나, 토스 WTS > 설정 > Open API > 허용 IP 를 "
                "바꾸거나, 등록한 네트워크에서 실행하세요. 신규 진입을 멈췄습니다.")
    return ""


def toss_accepts(client) -> bool:
    """토스가 지금 이 PC 의 접속을 실제로 받아들이는지 (토큰 발급 성공 · IP 차단 아님).
    12-11: 저장한 허용 IP 와 공인 IP 조회값이 달라 '허용 IP 불일치'로 신규 진입을 멈췄지만, 토스는 토큰 발급·매도 체결을
    정상 처리하고 있었다 (토스에 IP 를 여러 개 등록했거나 IP 조회 서비스가 다른 값을 돌려준 경우) → 1시간 넘게 진입 보류.
    토스가 받아들이면 로컬 비교 결과보다 그쪽을 믿는다."""
    if client is None:
        return False
    try:
        return bool(getattr(client, "_token", "")) and not getattr(client, "ip_blocked", False) \
            and float(client.token_expires_in()) > 0
    except Exception:  # noqa: BLE001
        return False


MODE_KO = {"demo": "데모", "paper": "페이퍼", "live": "실거래"}


def already_running(port: int) -> bool:
    """같은 포트에 단타봇이 이미 떠 있으면 True (두 번 실행 방지)."""
    import socket
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.5):
            return True
    except OSError:
        return False


def notify_already_running() -> None:
    # 12-25: 창을 트레이에 숨겨 둔 때에도 "작업 표시줄에서 창을 찾아 주세요"라고만 해서 찾을 수 없었다
    msg = ("단타봇이 이미 실행 중입니다.\n\n창이 보이지 않으면 작업 표시줄 오른쪽 끝의 ∧ (숨겨진 아이콘)을 눌러 "
           "단타봇 아이콘을 누르세요.")
    if sys.platform == "win32":
        try:
            import ctypes
            ctypes.windll.user32.MessageBoxW(None, msg, "단타봇", 0x40)
            return
        except Exception:  # noqa: BLE001
            pass
    print(msg)


def migrate_legacy_data() -> None:
    """예전 버전은 exe 옆 data 폴더와 .env 에 저장했다. 사용자 폴더에 키가 없으면 한 번 옮겨 온다."""
    if not getattr(sys, "frozen", False) or (DATA_DIR / "vault.bin").exists() or (DATA_DIR / "keys.bin").exists():
        return
    import shutil
    for old in (APP_DIR, APP_DIR.parent):
        if (old / "data" / "vault.bin").exists() and (old / "data").resolve() != DATA_DIR.resolve():
            try:
                shutil.copytree(old / "data", DATA_DIR, dirs_exist_ok=True,
                                ignore=shutil.ignore_patterns("update", "*.log.*"))
                if (old / ".env").exists() and not ENV_PATH.exists():
                    shutil.copy2(old / ".env", ENV_PATH)
            except OSError:
                pass
            return


def ensure_env_file() -> None:
    """exe 하나만 받아 실행해도 되게: 옆에 .env 가 없으면 페이퍼 모드 기본 설정을 만들어 둔다."""
    if not getattr(sys, "frozen", False):
        return
    env = ENV_PATH
    if env.exists():
        return
    from config.settings import ROOT
    try:
        txt = (ROOT / ".env.example").read_text(encoding="utf-8")
    except OSError:
        txt = ""
    txt = txt.replace("BOT_MODE=demo", "BOT_MODE=paper") if "BOT_MODE=" in txt else "BOT_MODE=paper\n" + txt
    try:
        env.write_text(txt, encoding="utf-8")
    except OSError:
        pass


class Runner:
    def __init__(self, args):
        self.args = args
        USER_DIR.mkdir(parents=True, exist_ok=True)
        migrate_legacy_data()
        ensure_env_file()
        markets = ["KR", "US"] if args.market == "both" else [args.market.upper()]
        self.settings_by_market = {m: load_settings(args.mode, market=m) for m in markets}
        self.settings = next(iter(self.settings_by_market.values()))
        for s in self.settings_by_market.values():
            if args.port:
                s.ui_port = args.port
            if args.speed:
                s.demo_speed = args.speed
        setup_logging(self.settings)
        self.loop = asyncio.new_event_loop()
        self.engines: dict[str, Engine] = {}
        self.ui: UIServer | None = None
        self.ready = threading.Event()
        self.stopped = threading.Event()

    async def _main(self) -> None:
        mode = self.settings.mode
        # 1) 잠금 화면부터 띄운다: 시작 암호를 맞혀야 키를 복호화하고 엔진을 만든다
        from core.keystore import KeyStore
        gate = Gate(Vault(DATA_DIR), ENV_PATH, mode, KeyStore(DATA_DIR))
        self.ui = UIServer(None, port=self.settings.ui_port, gate=gate)
        self.ui.on_window = self.window_control
        await self.ui.start()
        self.ready.set()
        self._stop_evt = asyncio.Event()
        waiter = asyncio.create_task(gate.wait())
        stopper = asyncio.create_task(self._stop_evt.wait())
        await asyncio.wait({waiter, stopper}, return_when=asyncio.FIRST_COMPLETED)
        if not waiter.done():
            waiter.cancel()
            await self.ui.stop()
            return
        secrets = waiter.result()
        stopper.cancel()
        REDACT.add(list(secrets.values()))
        for s in self.settings_by_market.values():
            for k in ("client_id", "client_secret", "account_seq", "telegram_bot_token", "telegram_chat_id", *INTEL_KEYS):
                if secrets.get(k):
                    setattr(s.secrets, k, secrets[k])
        self._secrets = secrets
        self._gate = gate
        from core.updater import Updater
        self.updater = Updater()
        self.ui.on_update = self.handle_update
        # 화면만 업데이트한 적이 있으면 그 화면 파일로 (매매 코드가 바뀐 버전을 설치했으면 예전 패치는 지움)
        from core import ui_patch
        from ui import server as _srv
        try:
            ui_patch.cleanup(self.updater.code_hash, self.updater.build)
            self.updater.refresh_ui()
            a = ui_patch.active(self.updater.code_hash, self.updater.build)
            if a:
                _srv.set_static_dir(a[0])
        except Exception:  # noqa: BLE001
            logging.getLogger("main").warning("화면 패치 읽기 실패, 설치본 화면으로 엽니다", exc_info=True)
        # 지난 업데이트가 되돌려졌거나 설치가 안 끝났으면 알림
        try:
            self.updater.notice = self.updater.after_start()
        except Exception:  # noqa: BLE001
            self.updater.notice = ""
        if self.updater.notice:
            logging.getLogger("main").warning(self.updater.notice)
        # 설치 점검: 빠지거나 깨진 파일·시간대·구성 요소 (문제가 있으면 화면 안내 + '다시 설치')
        from core import selfcheck
        try:
            self.issues = selfcheck.run(_srv.static_dir())
        except Exception as e:  # noqa: BLE001
            self.issues = [f"설치 점검 실패: {e!r}"[:200]]
        self.updater.issues = self.issues
        self._engines_up = False
        spawn(self._post_update_check())
        self.ui.on_telegram = self.handle_telegram
        self.ui.on_pc = self.handle_pc
        self.ui.on_allowed_ip = self.handle_allowed_ip
        self.ui.on_intel = self.handle_intel
        self.ui.on_market_mode = self.set_market_mode
        self.ui.on_live_lock = self.handle_live_lock
        self.ui.on_paper = self.set_paper
        self.ui.on_review = self.run_review
        self.ui.on_explore = self.handle_explore
        self.ui.on_ask = self.handle_ask
        self.paper_engines: dict[str, Engine] = {}
        self.cand_engines: dict[str, Engine] = {}     # 후보 전략 페이퍼 (자동 판단 표의 2등을 실시간으로)
        from execution.penny_lane import PennyLanes
        self.penny = self.ui.penny = PennyLanes(self, DATA_DIR)   # 동전주 탭 (국내·미국): 가상 매매 → 조건 통과 시 실거래
        from execution.trend import TrendSleeves
        self.trend = self.ui.trend = TrendSleeves(self, DATA_DIR)  # 중기 추세 (국내·미국): 가상 → 검증·조건 통과 시 실거래
        from execution.overnight import KQ, OvernightSleeve
        self.overnight = self.ui.overnight = OvernightSleeve(self, DATA_DIR)   # 밤사이 보유 (국내 KODEX 200)
        self.overnight_kq = self.ui.overnight_kq = OvernightSleeve(self, DATA_DIR, **KQ)   # 밤사이 보유 (코스닥150)
        from execution.advisor import Advisor
        self.advisor = Advisor(DATA_DIR, self)                    # 자산 배분 판단 (Claude)
        self.ui.on_advice = self.handle_advice
        self._paper_lock = asyncio.Lock()
        self._shared = None
        from config.settings import _env as _cfg_env
        self.us_paper = bool(_cfg_env("US_PAPER_ONLY", False, bool))       # 실거래 모드에서도 미국은 페이퍼로
        self._tg = None
        self._alloc_wake = asyncio.Event()
        upd_task = asyncio.create_task(self._update_loop())
        self._clean_task = asyncio.create_task(self._cleanup_loop())
        self._backup_task = asyncio.create_task(self._backup_loop())
        self._vitals_task = asyncio.create_task(self._vitals_loop())
        # 코인 (김프 감시 + 페이퍼): 공개 시세만 쓰므로 모드와 상관없이 항상 돈다
        from coin.kimp import KimpMonitor

        def _fx():
            e = getattr(self, "engines", {}).get("US")
            return e.fx_krw if e and e.mode != "demo" else None      # 데모의 고정 환율이 김프 계산에 섞이지 않게 (12-30)
        from coin.positioning import PositioningPaper
        self.coin = KimpMonitor(DATA_DIR, fx_source=_fx)
        self.coin_fut = PositioningPaper(DATA_DIR)
        self.coin_fut_eth = PositioningPaper(DATA_DIR, coin="ETH")
        self.ui.coin, self.ui.coin_fut, self.ui.coin_fut_eth = self.coin, self.coin_fut, self.coin_fut_eth
        self.coin.start()
        self.coin_fut.start()
        self.coin_fut_eth.start()
        # 하루 요약 (텔레그램): 평일 16:10 에 전략별 오늘·누적 손익을 한 통으로
        from coin.overview import build_overview
        from notify.daily_summary import DailySummary
        from notify.telegram import Notifier
        self._sum_notifier = None

        def _notifier():
            m = self.settings.mode
            if m not in ("paper", "live") or not getattr(self, "engines", None) or not self.settings.notify.daily_report:
                return None
            n = self._sum_notifier
            if n is None or n.mode != m:
                n = self._sum_notifier = Notifier(self.settings, m)
            return n
        self.summary = DailySummary(DATA_DIR, lambda: {**build_overview({**(getattr(self, "engines", {}) or {}),
                                                                          **{f"{m}_P": e for m, e in (getattr(self, "paper_engines", {}) or {}).items()},
                                                                          **{f"{m}_C": e for m, e in (getattr(self, "cand_engines", {}) or {}).items()}},
                                                                         self.coin, [self.coin_fut, self.coin_fut_eth]),
                                                          **self._extras()},
                                    _notifier)
        sum_task = asyncio.create_task(self.summary.run())
        # 자금 배분 제안: 5분마다 점검, 새 '옮기기·경고' 제안은 텔레그램으로 하루 한 번
        from execution.allocation import Allocator
        self.alloc = self.ui.alloc = Allocator(DATA_DIR)
        self.summary.alloc = self.alloc
        # 전체 자산 기록 (실제 계좌, 입출금 추정 제외)
        from execution.asset_track import AssetTracker
        self.assets = self.ui.assets = AssetTracker(DATA_DIR)
        # 코인 현물·선물 탭: 전략 자동 선택 · 가상 매매 · 조건을 넘으면 실거래(현물) · 스스로 진단
        from coin.lanes import CryptoHub

        def _assets_total():
            nv = getattr(self.assets, "now_view", None) or {}
            return nv.get("total")

        def _lane_notify(text: str):
            spawn(self._tg_send("LANE", [text]))
        self.crypto = self.ui.crypto = CryptoHub(DATA_DIR, {"BTC": self.coin_fut, "ETH": self.coin_fut_eth},
                                                 notify=_lane_notify, assets_fn=_assets_total, keys_fn=lambda: self._secrets)
        self.crypto.start()
        self.ui.extras = self._extras
        alloc_task = asyncio.create_task(self._alloc_loop())
        ledger_task = asyncio.create_task(self._ledger_loop())
        study_task = asyncio.create_task(self._price_study_loop())
        trend_task = asyncio.create_task(self._trend_loop())
        watch_task = asyncio.create_task(self._watch_loop())
        while True:
            switched = await self._session(mode, secrets)
            if not switched:
                break
            mode = switched
        upd_task.cancel()
        sum_task.cancel()
        alloc_task.cancel()
        ledger_task.cancel()
        study_task.cancel()
        trend_task.cancel()
        watch_task.cancel()
        if self._sum_notifier is not None:
            await self._sum_notifier.close()
        await self.coin.stop()
        await self.coin_fut.stop()
        await self.coin_fut_eth.stop()
        await self.crypto.stop()
        await self.ui.stop()

    async def ledger_refresh(self, full: bool = False) -> dict:
        """토스 기준 이번 달 판매수익 (봇·중기 추세·직접 매매로 나눠) 계산해 각 엔진 화면에 넣는다."""
        from broker.toss_client import TossClient
        from datetime import datetime
        from execution.toss_ledger import KST, TossLedger
        eng = getattr(self, "engines", {}) or {}
        live = [e for e in eng.values() if e.mode == "live" and isinstance(e.md, TossClient)]
        if not live:
            return {"ok": False, "msg": "실거래에서만 계산합니다"}
        led = self.__dict__.get("_ledger") or TossLedger(DATA_DIR)
        self._ledger = led
        self._ledger_attach()                    # 엔진이 새로 생겼거나(모드 전환·재시작) 아직 안 붙었으면
        try:
            await led.refresh(live[0].md, full=full)
            led.error = ""
        except Exception as e:  # noqa: BLE001
            led.error = f"{getattr(e, 'code', '')} {e!r}"[:120]
            logging.getLogger("main").warning("토스 주문 내역 조회 실패: %s", led.error)
        bot, lane = set(), set()
        pl = getattr(self, "penny", None)
        for e in list(live) + [p for p in ((getattr(pl, "engines", None) or {}).values() if pl else [])
                               if getattr(p, "lane_live", False)]:
            b, l = e.bot_oids()
            bot |= b
            lane |= l
        month = datetime.now(KST).strftime("%Y-%m")
        kr = eng.get("KR")
        net = {}
        if kr is not None and kr.mode == "live":
            for r in kr.db._query("SELECT day, symbol, SUM(net) AS n FROM trades WHERE mode='live' AND day LIKE ? "
                                  "GROUP BY day, symbol", (f"{month}%",)):
                net[(r["day"], r["symbol"])] = float(r["n"] or 0)
        v = led.compute(month, bot, lane, net if (led.st.get("orders") and not led.error) else None)   # 못 읽었으면 점검 안 함
        v["error"] = led.error
        for m, e in eng.items():
            mv = v.get(m) or {}
            for r in list(mv.get("rows") or []) + list(mv.get("checks") or []):
                try:
                    r["name"] = e.scanner.name(r["symbol"])
                except Exception:  # noqa: BLE001
                    r["name"] = r["symbol"]
            e.toss_month = {**mv, "month": month, "at": v["at"], "error": led.error}
        return {"ok": not led.error, **v}

    def _ledger_attach(self) -> None:
        """저장된 토스 주문 내역을 엔진에 붙인다 (차트의 내 매수·매도 표시, 내 주식 매매 기록용)."""
        from execution.toss_ledger import TossLedger
        led = self.__dict__.get("_ledger") or TossLedger(DATA_DIR)
        self._ledger = led

        def kick(self=self):
            if time.monotonic() - getattr(self, "_ledger_kick_at", -1e9) < 120:
                return
            self._ledger_kick_at = time.monotonic()
            spawn(self.ledger_refresh())
        for e in (getattr(self, "engines", {}) or {}).values():
            e.ledger, e.ledger_kick = led, kick

    # ------------------------------------------------------------------ 적정 매수가·추천 매도가 전체 검증
    def _study_path(self, m: str) -> Path:
        return DATA_DIR / f"price_study_{m.lower()}.json"

    def _study_attach(self) -> None:
        for m, e in (getattr(self, "engines", {}) or {}).items():
            try:
                e.price_study = json.loads(self._study_path(m).read_text(encoding="utf-8"))
            except (OSError, ValueError):
                e.price_study = None

    async def run_price_study(self, m: str, n_sample: int = 400, progress=None) -> dict | None:
        """시장 하나: 전 종목 목록에서 무작위 n 종목 일봉 200개 → 거래대금 걸러 → 방법별 검증 (계산은 따로 스레드)."""
        import random
        from datetime import datetime
        from broker.toss_client import TossClient
        from execution.price_study import study_many
        e = (getattr(self, "engines", {}) or {}).get(m)
        if e is None or not isinstance(e.md, TossClient):
            return None
        exs = ("KOSPI", "KOSDAQ") if m == "KR" else ("NASDAQ", "NYSE")
        syms: list[str] = []
        for ex in exs:
            res = await e.md._request("GET", "/api/v1/stocks/all", "STOCK_ALL",
                                      params={"market": ex, "securityType": "STOCK", "commonShare": "true"})
            syms += [r["symbol"] for r in res or [] if r.get("symbol") and "스팩" not in (r.get("name") or "")]
        rnd = random.Random(f"{m}-{datetime.now().strftime('%G-%V')}")      # 같은 주에는 같은 표본
        pick = rnd.sample(syms, min(n_sample, len(syms)))
        series: dict[str, list[dict]] = {}
        sem = asyncio.Semaphore(4)
        floor = 5e8 if m == "KR" else 5e6                                  # 하루 거래대금 5억 원 / 500만 달러 이상
        fails = [0]
        logging.getLogger("main").info("적정가 전체 검증 %s 시작: %d종목 일봉을 받습니다", m, len(pick))

        async def one(s):
            async with sem:
                try:
                    rows = await e.md.get_daily_candles(s, 200)      # 토스 일봉은 한 번에 최대 200개 (220 이면 거부됐다)
                except Exception:  # noqa: BLE001
                    fails[0] += 1
                    return
                tv = [r["c"] * r.get("v", 0) for r in rows[-20:]]
                if len(rows) >= 120 and tv and sum(tv) / len(tv) >= floor:
                    series[s] = rows
        await asyncio.gather(*(one(s) for s in pick))
        if len(series) < 30:
            logging.getLogger("main").warning("적정가 전체 검증 %s: 쓸 수 있는 종목이 %d개뿐이라 건너뜀 (조회 실패 %d)",
                                              m, len(series), fails[0])
            return None
        res = await asyncio.get_running_loop().run_in_executor(None, study_many, series, m)
        res["at"] = datetime.now().isoformat(timespec="minutes")
        res["sample"] = len(pick)
        self._study_path(m).write_text(json.dumps(res, ensure_ascii=False), encoding="utf-8")
        logging.getLogger("main").info("적정가 전체 검증 %s: %d종목 · 매수 %s · 매도 %s", m, res["symbols"],
                                       res["best_buy"], res["best_sell"])
        return res

    async def _price_study_loop(self) -> None:
        """일주일에 한 번, 그 시장이 닫혀 있을 때 전체 검증을 다시 한다 (PC 에서)."""
        from datetime import datetime
        from broker.toss_client import TossClient
        await asyncio.sleep(240)
        while True:
            try:
                self._study_attach()
                for m, e in list((getattr(self, "engines", {}) or {}).items()):
                    if not isinstance(e.md, TossClient):
                        continue
                    old = getattr(e, "price_study", None) or {}
                    try:
                        age = (datetime.now() - datetime.fromisoformat(old["at"])).days if old.get("at") else 99
                    except ValueError:
                        age = 99
                    from execution.price_study import STUDY_VER
                    stale = age >= 7 or old.get("ver") != STUDY_VER          # 검증 방식이 바뀌었으면 바로 다시
                    if stale and not e._is_market_hours():
                        await self.run_price_study(m)
                        self._study_attach()
            except asyncio.CancelledError:
                raise
            except Exception as ex:  # noqa: BLE001
                from broker.base_client import BrokerError
                if isinstance(ex, BrokerError) and ex.code in ("access_denied", "rate-limit-exceeded"):
                    # 12-23: 허용 IP 차단 중 30분마다 같은 오류 전체를 남겼다 → 한 줄만, 다음 차례에 다시
                    logging.getLogger("main").info("적정가 전체 검증: 토스가 막아(%s) 다음 차례에 다시 합니다", ex.code)
                else:
                    logging.getLogger("main").warning("적정가 전체 검증 실패", exc_info=True)
            await asyncio.sleep(1800)

    async def _ledger_loop(self) -> None:
        """토스 기준 이번 달 손익: 시작 3분 뒤 전체 기간, 그다음 10분마다 최근 5일만.
        12-11: 이 작업이 엔진보다 먼저 시작해 주문 내역을 붙일 엔진이 없었다 → 차트에 '내 매수·매도'가 안 보임.
        엔진이 생길 때까지 기다렸다 붙이고, 계산할 때마다 다시 붙인다."""
        for _ in range(120):
            if getattr(self, "engines", None):
                break
            await asyncio.sleep(1)
        try:
            self._ledger_attach()
        except Exception:  # noqa: BLE001
            first_warn(logging.getLogger("main"), "토스 주문 내역 붙이기 실패")
        await asyncio.sleep(180)
        full = True
        while True:
            try:
                await self.ledger_refresh(full=full)
                full = False
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                logging.getLogger("main").warning("토스 기준 손익 계산 실패", exc_info=True)
            await asyncio.sleep(600)

    async def _trend_loop(self) -> None:
        """중기 추세: 1분마다 (일봉·검증은 안에서 몇 시간·일주일마다). 실거래·페이퍼가 켜진 실행에서만."""
        await asyncio.sleep(120)                      # 엔진이 시세·잔고·총자산을 받은 뒤부터
        while True:
            try:
                eng = getattr(self, "engines", {}) or {}
                if eng and getattr(self, "_shared", None) is not None:
                    for m, e in eng.items():
                        if m in ("KR", "US"):
                            e.trend_reserve = (lambda m=m: self.trend.reserve(m))
                            e.trend_syms = self.trend.symbols(m)
                            if m == "KR":                 # 밤사이 보유 종목도 '내 주식'에서 뺀다
                                e.managed_extra = {getattr(o, "sym", "") for o in (self.overnight, self.overnight_kq)} - {""}
                    await self.trend.tick()
                    await self.overnight.tick()
                    await self.overnight_kq.tick()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                logging.getLogger("main").warning("중기 추세 점검 실패", exc_info=True)
            await asyncio.sleep(30)                   # 밤사이 보유는 단일가 몇 분 안에 주문해야 해서 30초마다

    async def _alloc_loop(self) -> None:
        from datetime import datetime as _dt, timedelta as _td, timezone as _tz
        await asyncio.sleep(90)                      # 엔진이 시세·잔고를 받은 뒤부터
        if getattr(self, "issues", None):            # 설치 점검 문제는 휴대폰으로도 한 번
            try:
                await self._tg_send("SELFCHECK", ["[단타봇] 설치 점검에서 문제를 찾았습니다: " + " · ".join(self.issues)
                                             + "\n프로그램 위쪽 '다시 설치'를 누르면 최신 설치 파일로 다시 깝니다."])
            except Exception:  # noqa: BLE001
                pass
        while True:
            try:
                eng = getattr(self, "engines", {}) or {}
                if eng:
                    try:                     # 자금 배분 점검이 실패해도 자산 기록은 따로
                        self.assets.update(eng)
                        await self._send_asset_alerts()
                    except Exception:  # noqa: BLE001
                        logging.getLogger("main").warning("전체 자산 기록 실패", exc_info=True)
                    await self._calibrate_fills()
                    try:                     # 경제 일정 자동 갱신 (한 달에 한 번, 실패하면 예전 표 그대로)
                        from core.econ import refresh as _econ_refresh
                        await _econ_refresh()
                    except Exception:  # noqa: BLE001
                        first_warn(logging.getLogger("main"), "경제 일정 갱신 실패 (예전 표 그대로 씀)")
                    try:
                        await self._db_maintenance()
                    except Exception:  # noqa: BLE001
                        logging.getLogger("main").warning("기록 파일 정리 실패", exc_info=True)
                    try:
                        await self._review_tick()
                    except Exception:  # noqa: BLE001
                        logging.getLogger("main").warning("주간 AI 진단 실패", exc_info=True)
                    try:                     # 운용 금액 완전 자동 (단타·동전주·코인·장기 모으기)
                        self._auto_capital()
                    except Exception:  # noqa: BLE001
                        logging.getLogger("main").warning("운용 금액 자동 맞추기 실패", exc_info=True)
                    try:                     # 자산 배분 판단 (Claude): 4시간마다 · 옮길 돈이 있으면 알림
                        await self._advise()
                    except Exception:  # noqa: BLE001
                        logging.getLogger("main").warning("자산 배분 판단 실패", exc_info=True)
                    await self.alloc.refresh_market()
                    self.alloc.check(eng, self.coin, [self.coin_fut, self.coin_fut_eth])
                    applied = await self.alloc.auto_apply(eng)
                    if self.settings.mode in ("paper", "live") and self.settings.secrets.telegram_bot_token:
                        day = _dt.now(_tz(_td(hours=9))).date().isoformat()
                        fresh = self.alloc.new_for_today(day)
                        # 바로 적용할 수 있는 제안(앱 안의 설정 변경)은 텔레그램에 수락·거절 버튼과 함께 하나씩 보낸다
                        sent_btn = set()
                        tg = getattr(self, "_tg", None)
                        for it in fresh:
                            if tg is not None and getattr(tg, "enabled", False) and (it.get("action") or {}).get("kind") == "cmd":
                                if await self._propose_tg(tg, it):
                                    sent_btn.add(it["key"])
                        lines = ([f"- {i['title']}: {i['detail']}" for i in fresh if i["key"] not in sent_btn]
                                 + [f"- {m}" for m in applied])
                        if lines:
                            from notify.telegram import Notifier
                            n = Notifier(self.settings, self.settings.mode)
                            try:
                                await n.send("ALLOC", "자금 배분 판단\n" + "\n".join(lines), 0)
                            finally:
                                await n.close()
                self._alloc_err = ""
            except Exception as e:  # noqa: BLE001
                # 조용히 넘기지 않는다: 같은 오류는 한 번만 경고로 남긴다 (예전엔 debug 라 제안이 안 떠도 알 수 없었다)
                msg = f"자금 배분 점검 실패: {e!r}"[:300]
                if msg != getattr(self, "_alloc_err", ""):
                    logging.getLogger("main").warning(msg, exc_info=True)
                self._alloc_err = msg
            self._alloc_wake.clear()
            try:                                     # 5분마다, 또는 입금·환전으로 주문가능이 바뀌면 바로
                await asyncio.wait_for(self._alloc_wake.wait(), 300)
                await asyncio.sleep(3)
            except asyncio.TimeoutError:
                pass

    async def _my_propose(self, text, accept, decline, decline_label, key, accept_label="수락", extra=None,
                          extra_label="") -> bool:
        tg = getattr(self, "_tg", None)
        if tg is None or not tg.enabled:
            return False
        from notify.mute import muted
        if muted("MY"):                                  # 내 주식 확인 알림을 끈 경우 (앱 화면에서는 그대로 보임)
            return False
        if getattr(tg, "resolver", None) is None:
            tg.resolver = self._tg_resolve
        return bool(await tg.propose(text, accept, decline, decline_label, key=key, accept_label=accept_label,
                                     extra=extra, extra_label=extra_label))

    # ------------------------------------------------------------------ 텔레그램 '제주항공 절반 매도'
    def _tg_holdings(self) -> list[dict]:
        """매도할 수 있는 것: 봇 포지션(국내·미국 실거래)과 내 주식."""
        out = []
        for m, e in (getattr(self, "engines", {}) or {}).items():
            for sym, p in list(e.pf.positions.items()):
                out.append({"m": m, "e": e, "kind": "bot", "symbol": sym, "name": p.name or e.scanner.name(sym),
                            "qty": int(p.qty), "avg": float(p.avg_price), "last": float(e.last_price(sym) or p.last_price or 0)})
            my = getattr(e, "my", None)
            for r in (getattr(my, "rows", None) or []):
                if int(r.get("qty") or 0) > 0:
                    out.append({"m": m, "e": e, "kind": "my", "symbol": r["symbol"], "name": r["name"], "qty": int(r["qty"]),
                                "avg": float(r["avg"]), "last": float(r.get("last") or 0)})
        return out

    @staticmethod
    def _norm(s: str) -> str:
        return "".join(str(s).lower().split())

    async def _tg_hide(self, name: str, hide: bool) -> str:
        """/hide 셀리나 → 내 주식 목록·알림·텔레그램에서 뺀다. /unhide 는 뺀 목록에서 찾아 되돌린다."""
        q = self._norm(name)
        if not q:
            return "종목 이름을 같이 보내 주세요. 예: /hide 셀리나"
        cands = []
        for m, e in (getattr(self, "engines", {}) or {}).items():
            my = getattr(e, "my", None)
            if my is None:
                continue
            pool = [(r["symbol"], r["name"]) for r in my.rows] if hide else \
                [(h["symbol"], h["name"]) for h in my.view().get("hidden") or []]
            cands += [(my, s, n) for s, n in pool if q in self._norm(n) or q == self._norm(s)]
        if not cands:
            return f"'{name}'에 맞는 {'보유' if hide else '뺀'} 종목이 없습니다."
        if len(cands) > 1:
            return "여러 종목이 맞습니다. 더 정확히 보내 주세요: " + ", ".join(n for _, _, n in cands)
        my, s, _n = cands[0]
        return my.hide(s, hide)["msg"]

    async def _tg_sell(self, text: str) -> str | None:
        """'제주항공 절반 매도' → 보유 종목을 찾아 확인 버튼. 실행은 버튼 두 번(정말 매도)으로만."""
        from core.market import fmt_money, fmt_px
        from notify.telegram_control import parse_sell
        name, frac, qty = parse_sell(text)
        hold = self._tg_holdings()
        if not name:
            if not hold:
                return "팔 수 있는 보유 종목이 없습니다."
            return "어떤 종목을 팔지 함께 보내 주세요. 예: 제주항공 절반 매도\n보유: " + ", ".join(
                sorted({h["name"] for h in hold}))[:600]
        def find(q: str) -> list:
            exact = [h for h in hold if q in (self._norm(h["name"]), self._norm(h["symbol"]))]
            return exact or [h for h in hold if q in self._norm(h["name"]) or q == self._norm(h["symbol"])]
        cands = find(self._norm(name))
        if not cands:
            # 12-25: '제주항공을 절반 매도', '12/25 에 산 제주항공 매도' 처럼 조사나 다른 말이 붙으면 낱말별로 다시 찾는다
            # ('주식·종목·보유' 같은 흔한 말은 이름으로 보지 않는다. 여러 종목이 걸리면 아래에서 더 정확히 보내 달라고 한다)
            seen: dict[int, dict] = {}
            for tok in name.split():
                for k in {tok, re.sub(r"(을|를|은|는|이|가|도|에서|에)$", "", tok)}:
                    k = self._norm(k)
                    if len(k) >= 2 and k not in _SELL_GENERIC:
                        seen.update({id(h): h for h in find(k)})
            cands = list(seen.values())
        if not cands:
            if not hold:
                return f"'{name}': 지금 보유한 종목이 없습니다."
            return f"보유 종목에서 '{name}'을(를) 찾지 못했습니다.\n보유: " + ", ".join(sorted({h["name"] for h in hold}))[:600]
        if len({h["symbol"] for h in cands}) > 1:
            return f"'{name}'에 맞는 종목이 여럿입니다. 이름을 더 정확히 보내 주세요: " + ", ".join(sorted({h["name"] for h in cands}))
        tg = getattr(self, "_tg", None)
        if tg is None:
            return "텔레그램이 꺼져 있습니다."
        for h in cands:                          # 같은 종목을 봇과 내가 따로 들고 있으면 둘 다 따로 묻는다
            n_all = h["qty"]
            if qty is not None:
                n = max(1, min(qty, n_all))
            elif frac is not None:
                n = n_all if frac >= 1 else max(1, int(n_all * frac))
            else:
                n = None
            who = "내 주식" if h["kind"] == "my" else "봇 포지션"
            pct = (h["last"] / h["avg"] - 1) * 100 if h["avg"] and h["last"] else 0.0
            pnl = (h["last"] - h["avg"]) * n_all if h["last"] else 0.0
            head = (f"📤 매도 확인: {h['name']} ({who})\n"
                    f"{n_all}주 · 평균 {fmt_px(h['symbol'], h['avg'])} → 지금 {fmt_px(h['symbol'], h['last'])} "
                    f"({pct:+.1f}%, {fmt_money(h['m'], pnl, signed=True)})\n")

            def runner(h=h):
                async def go(n: int) -> str:
                    if h["kind"] == "my":
                        return (await h["e"].my.sell(h["symbol"], qty=n))["msg"]
                    r = await h["e"].command("close_part", {"symbol": h["symbol"], "qty": n})
                    return r.get("msg") or ("청산 주문을 냈습니다" if r.get("ok") else "청산하지 못했습니다")
                return go
            go = runner()

            async def cancel(h=h) -> str:
                return f"{h['name']} 매도를 취소했습니다"
            if n is not None:
                label = "전부" if n >= n_all else f"{n}주"
                await tg.propose(head + f"\n'{label} 매도'를 누르고 한 번 더 확인하면 시장가로 {n}주를 팝니다.",
                                 lambda go=go, n=n: go(n), cancel, "취소", ttl_s=600, accept_label=f"{label} 매도 ({n}주)")
            else:
                half = n_all // 2
                await tg.propose(head + "\n얼마나 팔지 고른 뒤 한 번 더 확인하면 시장가로 팝니다.",
                                 lambda go=go, n_all=n_all: go(n_all), cancel, "취소", ttl_s=600,
                                 accept_label=f"전부 매도 ({n_all}주)",
                                 **({"extra": (lambda go=go, half=half: go(half)), "extra_label": f"절반 매도 ({half}주)"}
                                    if half >= 1 else {}))
        return ""

    def _my_resolve(self, key: str):
        """내 주식 버튼 (key = my(손절선)/ms(차트 손절 신호)/mu(익절·급등) + 시장 2자 + 종목 + 날짜 10자):
        다시 켠 뒤에도 오늘 물은 것이면 이어서."""
        up = key.startswith("mu")
        sig = key.startswith("ms")
        m, sym, day = key[2:4], key[4:-10], key[-10:]
        e = (getattr(self, "engines", {}) or {}).get(m)
        my = getattr(e, "my", None)
        if my is None or day != e.day.isoformat():
            return None

        async def accept() -> str:
            return (await my.sell(sym))["msg"]

        async def decline() -> str:
            return my.hold(sym, "up" if up else "sig" if sig else "stop")["msg"]

        async def half() -> str:
            return (await my.sell(sym, 0.5))["msg"]
        r = next((x for x in my.rows if x["symbol"] == sym), None)
        n2 = int((r or {}).get("qty") or 0) // 2
        ex = (half, f"절반 매도 ({n2}주)") if n2 >= 1 else (None, "")
        return (accept, decline, "계속 보유", "전부 매도", *ex) if up else (accept, decline, "오늘은 보류", "손절", *ex)

    def _tg_wire(self, tg):
        """텔레그램 원격 조작에 이 프로그램의 기능을 잇는다 (만드는 곳이 둘이라 한 곳에서)."""
        tg.on_ask, tg.resolver = self._tg_ask, self._tg_resolve
        tg.on_sell, tg.on_hide, tg.on_paper = self._tg_sell, self._tg_hide, self._paper_text
        tg.on_update = self._tg_update_cmd
        tg.on_save = self._tg_save
        return tg

    @staticmethod
    def _parse_won(text: str) -> int | None:
        """'5000' · '5,000원' · '1만' · '5천' · '1.5만' · '1만5천' · '1만 5000원' → 원. 못 읽으면 None (음수·글자 섞인 것 포함)."""
        import re
        t = (text or "").strip().replace(",", "").replace(" ", "").replace("원", "")
        m = re.fullmatch(r"(?:(\d+(?:\.\d+)?)만)?(?:(\d+(?:\.\d+)?)천)?(\d+(?:\.\d+)?)?", t)
        if not m or not any(m.groups()):
            return None
        try:
            v = float(m.group(1) or 0) * 10_000 + float(m.group(2) or 0) * 1_000 + float(m.group(3) or 0)
        except ValueError:
            return None
        return int(round(v)) if v == v and abs(v) < 1e12 else None

    async def _tg_save(self, arg: str) -> str:
        """/save 5000 · /save auto: 장기 모으기 하루 금액. 버튼을 한 번 더 눌러야 바뀐다."""
        from core.market import fmt_money
        from execution.saver import MAX_AMOUNT, MIN_AMOUNT
        kr = (getattr(self, "engines", {}) or {}).get("KR")
        sv = getattr(kr, "saver", None) if kr is not None else None
        tg = getattr(self, "_tg", None)
        if sv is None or tg is None:
            return "장기 모으기를 쓸 수 없는 실행입니다."
        v = sv.view()
        now = f"지금 하루 {fmt_money('KR', v['amount'])}" + (" (직접 정함)" if v.get("manual") else " (자동)" if v.get("auto") else "")
        a = (arg or "").strip()
        if not a:
            return f"{now}\n바꾸려면 '/save 5000' 처럼 금액을, 프로그램에 맡기려면 '/save auto' 를 보내 주세요 ({MIN_AMOUNT:,}원 ~ {MAX_AMOUNT:,}원)."
        auto = a.lower() in ("auto", "자동")
        amt = None if auto else self._parse_won(a)
        if not auto and amt is not None:
            amt = int(round(amt / 1000.0)) * 1000
        if not auto and (amt is None or not MIN_AMOUNT <= amt <= MAX_AMOUNT):
            return f"금액을 읽지 못했습니다. '/save 5000' 처럼 {MIN_AMOUNT:,}원 ~ {MAX_AMOUNT:,}원 사이로 보내 주세요."
        if (auto and v.get("auto") and not v.get("manual")) or (not auto and v.get("manual") and int(v["amount"]) == amt):
            return f"이미 그렇게 돼 있습니다. {now}"

        async def accept() -> str:
            r = await kr.command("save_config", {"auto": True} if auto else {"amount": amt, "manual": True})
            if not r.get("ok"):
                return f"바꾸지 못했습니다: {r.get('msg', '')}"
            plan = ""
            try:                                          # 바뀐 금액으로 이번 달 계획·다음 매수 예상을 바로 다시 계산해 같이 알려 준다
                await kr._saver_cash_check()
                plan = ((sv.view().get("month") or {}).get("text")) or ""
            except Exception:  # noqa: BLE001
                plan = ""
            v2 = sv.view()
            head = (f"하루 금액을 다시 프로그램이 정합니다 (지금 {fmt_money('KR', v2['amount'])})" if auto
                    else f"하루 {fmt_money('KR', v2['amount'])}으로 정했습니다")
            return head + (f"\n{plan}" if plan else "")

        async def decline() -> str:
            return f"바꾸지 않았습니다. {now}"
        if getattr(tg, "resolver", None) is None:
            tg.resolver = self._tg_resolve
        what = "프로그램이 정하게(자동)" if auto else f"{fmt_money('KR', amt)}으로"
        ok = await tg.propose(f"🌱 장기 모으기 하루 금액을 {what} 바꿀까요?\n{now}"
                              + ("" if auto else "\n직접 정하면 프로그램이 금액을 자동으로 되돌리지 않습니다 (종목은 그대로 지수·금 세 종목)."),
                              accept, decline, "취소", ttl_s=3600, accept_label="바꾸기")
        return "" if ok else "확인 버튼을 보내지 못했습니다. 잠시 뒤 다시 보내 주세요."

    def _tg_resolve(self, key: str):
        """다시 켠 뒤 눌린 텔레그램 버튼: 같은 제안이 아직 남아 있으면 그 제안의 수락·거절."""
        if key == "upd":                                 # 새 버전 안내의 '지금 업데이트' (누르는 순간의 최신 버전을 설치)
            return self._tg_update_accept, self._tg_update_later, "나중에", "지금 업데이트"
        if key == "autostart":                           # Windows 를 켤 때 자동 실행 (한 번 물어봄)
            return self._tg_autostart_on, self._tg_autostart_later, "나중에", "켜기"
        if key[:2] in ("my", "mu", "ms") and len(key) > 16:
            return self._my_resolve(key)
        it = next((i for i in getattr(getattr(self, "alloc", None), "items", []) or []
                   if i.get("key") == key and (i.get("action") or {}).get("kind") == "cmd"), None)
        return self._tg_actions(it) if it else None

    def _tg_actions(self, it: dict):
        ac = it.get("action") or {}

        async def accept() -> str:
            e = (getattr(self, "engines", {}) or {}).get(ac.get("market"))
            if e is None:
                return "해당 시장 엔진이 꺼져 있어 적용하지 못했습니다"
            r = await e.command(ac["cmd"], ac.get("arg"))
            if not r.get("ok"):
                return f"적용하지 못했습니다: {r.get('msg', '')}"
            if ac.get("sweep") is not None:
                self.alloc.mark_swept("KR", float(ac["sweep"]))
            self.alloc.items = [i for i in self.alloc.items if i["key"] != it["key"]]
            e.log("info", f"텔레그램에서 수락: {it['title']}", "alloc")
            return f"적용했습니다: {it['title']}"

        async def decline() -> str:
            if ac.get("decline"):
                self.alloc.decline(it["key"])
                return f"거절했습니다 (30일 동안 다시 묻지 않음): {it['title']}"
            self.alloc.dismiss(it["key"], 3)
            return f"3일 동안 숨깁니다: {it['title']}"
        return accept, decline, ("거절 (30일)" if ac.get("decline") else "3일 숨기기")

    async def _propose_tg(self, tg, it: dict) -> bool:
        """자금 배분 제안 하나를 텔레그램 버튼으로: 수락 = 화면의 수락과 같은 명령, 거절 = 30일 묻지 않음 / 3일 숨김."""
        why = "\n".join(f"• {w}" for w in (it.get("why") or [])[:3])
        route = f"\n{it['from']} → {it['to']}" if it.get("from") and it.get("to") else ""
        text = f"💰 자금 배분 제안: {it['title']}{route}\n\n{it.get('detail', '')}" + (f"\n\n{why}" if why else "")
        if getattr(tg, "resolver", None) is None:
            tg.resolver = self._tg_resolve
        accept, decline, dl = self._tg_actions(it)
        return bool(await tg.propose(text, accept, decline, dl, key=it["key"]))

    def auto_all(self) -> dict:
        """운용 금액 모두 자동 (12-09 요청):
        - 국내·미국 단타: 토스 주문가능 전액을 따라감 (동전주 실거래 몫은 빼고, 보유가 없을 때 맞춤)
        - 국내·미국 동전주: 총자산의 5% (직접 정한 금액 해제)
        - 코인 현물·선물: 총자산의 5% (원래 자동)
        - 장기 모으기: 하루 금액 = (총자산 × 목표 비중 − 모은 평가액) ÷ 60거래일 (목표는 자산 배분 판단, 없으면 10%)"""
        done, wait = [], []
        for m, e in (getattr(self, "engines", {}) or {}).items():
            if e.s.risk.capital_max:
                done.append(f"{m} 단타")
                continue
            r = e.set_capital("max")
            (done if r.get("ok") else wait).append(f"{m} 단타")
        pl = getattr(self, "penny", None)
        for m, e in ((getattr(pl, "engines", None) or {}).items() if pl is not None else []):
            e.db.kv_set("lane_manual_capital", False)
            done.append(f"{m} 동전주")
        kr = (getattr(self, "engines", {}) or {}).get("KR")
        sv = getattr(kr, "saver", None)
        if sv is not None:
            sv.configure(auto=True)
            done.append("장기 모으기")
        self._auto_capital(force=True)
        if wait:
            return {"ok": False, "msg": f"{', '.join(wait)}: 토스 주문가능금액을 아직 못 받았습니다. 잠시 뒤 자동으로 다시 맞춥니다"}
        return {"ok": True, "msg": "운용 금액을 모두 자동으로 맞췄습니다"}

    def _auto_capital(self, force: bool = False) -> None:
        from config.settings import ENV_PATH as _ENV, _env
        eng = getattr(self, "engines", {}) or {}
        pl = getattr(self, "penny", None)
        for e in [*eng.values(), *((getattr(pl, "engines", None) or {}).values() if pl is not None else [])]:
            e.auto_all_cb = self.auto_all
            e.saver_auto_cb = lambda: self._saver_auto_amount(user=True)
        if not _env("AUTO_CAPITAL_ALL", False, bool) and not force and eng:
            r = self.auto_all()                     # 이 버전에서 한 번: 모두 자동으로 (사용자 요청)
            if r.get("ok"):
                set_env_value(_ENV, "AUTO_CAPITAL_ALL", "1")
                logging.getLogger("main").info("운용 금액을 모두 자동으로 맞췄습니다 (단타·동전주·코인·장기 모으기)")
            return
        sv = getattr(eng.get("KR"), "saver", None)
        if sv is not None and not sv.st.get("auto") and not sv.st.get("manual"):
            # 12-09: 장기 모으기는 기본이 자동 (예전 제안 수락이 자동을 꺼 둔 경우 포함).
            # 12-25: 사용자가 하루 금액을 직접 정했으면(manual) 그대로 둔다
            sv.st["auto"] = True
            sv.save()
        if sv is not None and not _env("SAVER_AUTO_ON", False, bool):
            # 12-09: '직접 정하기'를 없애고 완전 자동으로. 12:23 에 잘못 뜬 '장기 모으기 끄기' 제안 때문에 꺼 둔 것을 한 번 다시 켬
            # (이후 사용자가 '멈추기'를 누르면 그대로 둠)
            sv.ensure_auto_basket()
            if not sv.st.get("on"):
                sv.configure(on=True)
                logging.getLogger("main").info("장기 모으기를 자동 계획으로 다시 켰습니다 (지수·금 세 종목 똑같이)")
            sv.save()
            set_env_value(_ENV, "SAVER_AUTO_ON", "1")
        self._saver_auto_amount()

    def _saver_auto_amount(self, user: bool = False) -> None:
        """장기 모으기 하루 금액 자동 계산. user=True: 사용자가 방금 '자동'으로 되돌렸을 때 (오늘 몫을 넣었어도, 차이가 작아도 바로 맞춤)."""
        sv = getattr((getattr(self, "engines", {}) or {}).get("KR"), "saver", None)
        total = (getattr(getattr(self, "assets", None), "now_view", None) or {}).get("total")
        if sv is None or not sv.st.get("auto") or not total:
            return
        from execution.saver import AUTO_TARGET, auto_amount, auto_change
        target = AUTO_TARGET
        adv = getattr(self, "advisor", None)
        last = (getattr(adv, "st", {}) or {}).get("last") or {}
        for t in last.get("targets") or []:
            if "장기" in str(t.get("bucket", "")):
                target = max(0.0, min(0.6, float(t.get("pct") or 0) / 100.0))
                # 12-25: 배분 판단의 비중은 '토스 + 업비트 + 보유 현금(사용자 입력)' 전체에 대한 것인데 금액은 토스 계좌만으로 계산했다
                # (토스 6.7만원 · 보유 현금 200만원 · 목표 8% → 토스 기준으론 이미 넘쳐 하루 최소 1,000원에 머묾) → 같은 전체로 계산
                total = float(total) + float((getattr(adv, "st", {}) or {}).get("cash") or 0.0) \
                    + float((last.get("parts") or {}).get("upbit") or 0.0)
                break
        v = sv.view()
        old = int(sv.st["amount"])
        import datetime as _dt
        if not user and sv.st.get("funded_day") == _dt.date.today().isoformat():      # 오늘 몫을 넣었으면 내일까지 그대로 (12-11)
            return
        have = v["value"] + v["carry"]
        amt = auto_amount(total, target, have) if user else auto_change(old, total, target, have)
        if amt is not None and amt != old:
            sv.st["amount"] = amt
            sv.save()
            logging.getLogger("main").info("장기 모으기 하루 금액 자동: %s원 (목표 총자산 %s원의 %.0f%%)", f"{amt:,}",
                                           f"{round(total):,}", target * 100)

    def _fx_view(self, assets: dict | None) -> dict | None:
        """환율 따로 보기: 달러 노출, 환율 위치(20일 평균·1년 범위), 기록 시작 이후 환율 손익."""
        ex = getattr(getattr(self, "assets", None), "fx_now", None)
        us = (getattr(self, "engines", {}) or {}).get("US")
        fx = (ex or {}).get("fx") or (us.fx_krw if us is not None else None)
        if not fx:
            return None
        al = getattr(self, "alloc", None)
        mk = al.fx_view(fx) if al is not None else None
        out = {"now": fx, "exp": ex, "market": mk,
               "gain": ((assets or {}).get("parts") or {}).get("fx") if (assets or {}).get("ready") else None}
        if al is not None and len(al.fx_hist) >= 2:
            out["prev"] = al.fx_hist[-2] if abs(al.fx_hist[-1] - fx) < 0.05 else al.fx_hist[-1]
        return out

    def _extras(self) -> dict:
        """전체 탭·텔레그램 요약에 붙이는 것: 전체 자산, 페이퍼 vs 실거래, 미국 양도차익. 30초 캐시."""
        now = time.monotonic()
        c = getattr(self, "_extras_cache", None)
        if c and now - c[0] < 30:
            return c[1]
        from datetime import datetime as _dt, timedelta as _td, timezone as _tz
        from execution.insights import compare_recent, compare_summary, us_tax
        out: dict = {"assets": self.assets.view() if getattr(self, "assets", None) else None, "compare": {}, "tax": None}
        out["fxv"] = self._fx_view(out["assets"])
        week0 = (_dt.now(_tz(_td(hours=9))) - _td(days=7)).date().isoformat()
        for m, e in (getattr(self, "engines", {}) or {}).items():
            if e.mode != "live":
                continue
            try:
                days = compare_recent(e.db, 20)
                out["compare"][m] = {"days": days, "sum": compare_summary(days),
                                     "week": compare_summary([d for d in days if d["day"] > week0])}
            except Exception:  # noqa: BLE001
                first_warn(logging.getLogger("main"), "화면 카드 계산 실패: 실제 vs 리플레이 비교")
        out["cand"] = {}
        for m, b in (getattr(self, "cand_engines", {}) or {}).items():
            a = (getattr(self, "paper_engines", {}) or {}).get(m)
            live = self.engines.get(m)
            if a is None or live is None or not b.cand:
                continue
            try:
                since = b.cand["since"]
                q = "SELECT day, SUM(net) AS net, COUNT(*) AS n FROM trades WHERE mode='paper' AND day>=? GROUP BY day"
                rb, ra = b.db._query(q, (since,)), live.db._query(q, (since,))
                cap_b, cap_a = float(b.s.risk.capital or 0), float(a.s.risk.capital or 0)
                out["cand"][m] = {**b.cand, "days": len({r["day"] for r in rb} | {r["day"] for r in ra}),
                                  "b_ret": sum(float(r["net"] or 0) for r in rb) / cap_b if cap_b else 0.0,
                                  "a_ret": sum(float(r["net"] or 0) for r in ra) / cap_a if cap_a else 0.0,
                                  "b_n": sum(int(r["n"]) for r in rb), "a_n": sum(int(r["n"]) for r in ra)}
            except Exception:  # noqa: BLE001
                first_warn(logging.getLogger("main"), "화면 카드 계산 실패: 후보 전략 비교")
        import json as _json
        from execution.insights import missed_summary, stop_summary, time_table
        out["stops"], out["times"], out["autoblock"], out["missed"] = {}, {}, {}, {}
        for m, e in (getattr(self, "engines", {}) or {}).items():
            try:
                mrec = _json.loads((DATA_DIR / f"missed_{m.lower()}.json").read_text(encoding="utf-8")).get("recs", [])
            except (OSError, ValueError):
                mrec = []
            out["missed"][m] = {"sum": missed_summary(mrec), "recent": sorted(mrec, key=lambda r: r.get("t") or "")[-8:][::-1]}
            try:
                out.setdefault("today", {})[m] = self._today_card(m, e)
            except Exception:  # noqa: BLE001
                first_warn(logging.getLogger("main"), "화면 카드 계산 실패: 오늘 카드")
            try:
                recs = _json.loads((DATA_DIR / f"stop_followup_{m.lower()}.json").read_text(encoding="utf-8")).get("recs", [])
            except (OSError, ValueError):
                recs = []
            out["stops"][m] = {"live": stop_summary([r for r in recs if r.get("mode") == "live"]),
                               "paper": stop_summary([r for r in recs if r.get("mode") == "paper"]),
                               "recent": sorted(recs, key=lambda r: r.get("exit_time") or "")[-8:][::-1]}
            try:
                out["times"][m] = time_table(e.db, m, 60)
            except Exception:  # noqa: BLE001
                first_warn(logging.getLogger("main"), "화면 카드 계산 실패: 시간대별 성적")
            out["autoblock"][m] = getattr(e, "autoblock_view", [])
            out.setdefault("events", {})[m] = e._events_view()
            try:
                from core.econ import event_check
                mat = _json.loads((DATA_DIR / f"wf_matrix_{m.lower()}.json").read_text(encoding="utf-8")).get("matrix", {})
                out["events"][m]["check"] = event_check(m, mat)
            except (OSError, ValueError):
                pass
        out["review"] = self._review_view()
        try:
            out["next"] = self._next_view()
        except Exception:  # noqa: BLE001
            first_warn(logging.getLogger("main"), "화면 카드 계산 실패: 다음 할 일")
        try:
            from backtest import explore
            out["explore"] = {"on": bool(getattr(self.settings, "explore", True)),
                              "markets": {m: explore.view(m) for m in (getattr(self, "engines", {}) or {})}}
        except Exception:  # noqa: BLE001
            first_warn(logging.getLogger("main"), "화면 카드 계산 실패: 조합 탐색")
        out["slip"] = {}
        for m in (getattr(self, "engines", {}) or {}):
            try:
                b = _json.loads((DATA_DIR / f"entry_slip_{m.lower()}.json").read_text(encoding="utf-8"))
                out["slip"][m] = {"strict": b.get("strict", []), "stats": b.get("stats", {})}
            except (OSError, ValueError):
                pass
        try:
            out["dq"] = _json.loads((DATA_DIR / "data_quality.json").read_text(encoding="utf-8")).get("days", [])[-20:]
        except (OSError, ValueError):
            out["dq"] = []
        us = (getattr(self, "engines", {}) or {}).get("US")
        if us is not None and us.mode == "live":
            try:
                out["tax"] = us_tax(us.db, _dt.now(_tz(_td(hours=9))).year, us.fx_krw)
            except Exception:  # noqa: BLE001
                first_warn(logging.getLogger("main"), "화면 카드 계산 실패: 미국 양도세")
        self._extras_cache = (now, out)
        return out

    async def _calibrate_fills(self) -> None:
        """장이 끝난 시장마다 하루 한 번: 실거래 vs 페이퍼(같은 신호) 체결 차이로 체결 보정을 맞춘다."""
        from backtest.auto_tune import calibrate_from_paper
        for m, e in (getattr(self, "engines", {}) or {}).items():
            if e.mode != "live" or m not in self.paper_engines or e._is_market_hours() or e.phase.value != "AFTER":
                continue
            day = e.day.isoformat()
            if e.db.kv_get("paper_calib_day", None, shared=True) == day:
                continue
            e.db.kv_set("paper_calib_day", day, shared=True)
            try:
                r = calibrate_from_paper(m, e.db, day)
            except Exception:  # noqa: BLE001
                logging.getLogger("main").warning("%s 체결 보정 실패", m, exc_info=True)
                continue
            try:
                self._stop_followup(m, e, day)
            except Exception:  # noqa: BLE001
                logging.getLogger("main").warning("%s 손절 사후 분석 실패", m, exc_info=True)
            try:
                self._missed(m, day)
            except Exception:  # noqa: BLE001
                logging.getLogger("main").warning("%s 놓친 신호 확인 실패", m, exc_info=True)
            try:
                await self._day_check(m, e, day)
            except Exception:  # noqa: BLE001
                logging.getLogger("main").warning("%s 장 마감 점검 실패", m, exc_info=True)
            try:
                self._dq_record(m, e, day)
            except Exception:  # noqa: BLE001
                logging.getLogger("main").warning("%s 데이터 품질 기록 실패", m, exc_info=True)
            try:
                self._entry_slip(m, e, day)
            except Exception:  # noqa: BLE001
                logging.getLogger("main").warning("%s 시간대별 체결 기록 실패", m, exc_info=True)
            if not r:
                continue
            for x in (self.paper_engines.get(m), self.cand_engines.get(m)):   # 페이퍼 체결에 바로 반영
                if x is not None:
                    x.s.risk.fill_penalty_ticks = r["penalty_ticks"]
            if r["pairs_today"] or r["changed"]:
                e.log("info", f"체결 보정: 오늘 같은 거래 {r['pairs_today']}쌍 · 누적 비교 {r['n']}개 → "
                              f"페이퍼·리플레이 체결을 {r['penalty_ticks']}틱 불리하게 계산"
                              + (" (바뀜, 다음 자동 판단부터 반영)" if r["changed"] else ""), "risk")

    # ------------------------------------------------------------------ 주간 AI 진단
    def _review_view(self) -> dict:
        import json as _json
        try:
            v = _json.loads((DATA_DIR / "ai_review.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            v = {}
        ready = any(getattr(getattr(e, "intel", None), "claude", None) is not None and e.intel.claude.ready
                    for e in (getattr(self, "engines", {}) or {}).values())
        return {**v, "key": ready, "running": bool(getattr(self, "_review_running", False))}

    async def _tg_ask(self, q: str, clear: bool) -> dict:
        return await self.handle_ask({"q": q, "clear": clear, "src": "tg"})

    def _claude(self):
        return next((c for c in (getattr(getattr(e, "intel", None), "claude", None)
                                 for e in (getattr(self, "engines", {}) or {}).values()) if c is not None and c.ready), None)

    async def _advise(self, force: bool = False) -> dict:
        adv = getattr(self, "advisor", None)
        if adv is None or not (force or adv.due()):
            return {"ok": False, "msg": "아직 다시 판단할 때가 아닙니다"}
        res = await adv.run(self._claude(), force=True)
        alerts = res.get("alerts") or []
        if alerts:
            self.ui.advice_alerts = alerts                 # 화면 알림 (다음 대시보드 요청 때)
            await self._tg_send("ALLOC", ["[자산 배분] 옮기면 좋은 돈\n" + "\n\n".join(alerts)])
        return res

    async def handle_advice(self, body: dict) -> dict:
        adv = self.advisor
        if body.get("action") == "run":
            return await self._advise(force=True)
        if "cash" in body:
            try:
                cash = float(str(body.get("cash") or 0).replace(",", ""))
            except ValueError:
                return {"ok": False, "msg": "숫자를 넣어 주세요"}
            r = adv.set_cash(cash, str(body.get("note") or ""))
            spawn(self._advise(force=True))
            return r
        return {"ok": True, **adv.view()}

    async def handle_ask(self, body: dict) -> dict:
        """화면 '봇에게 묻기': 지금 상태를 모아 Claude 에게 묻는다. 주문·설정은 건드리지 않는다."""
        from intel.ask import Asker, build_context
        if not hasattr(self, "_askers"):
            self._askers = {}
        asker = self._askers.setdefault(body.get("src") or "ui", Asker())   # 화면과 텔레그램은 대화를 따로 기억
        if body.get("clear"):
            asker.clear()
            return {"ok": True, "answer": ""}
        claude = next((c for c in (getattr(getattr(e, "intel", None), "claude", None)
                                   for e in (getattr(self, "engines", {}) or {}).values()) if c is not None and c.ready), None)
        if claude is None:
            return {"ok": False, "msg": "Claude API 키가 없습니다. 설정 > AI·재료에서 키를 넣으면 쓸 수 있습니다"}
        if getattr(self, "_asking", False):
            return {"ok": False, "msg": "앞 질문에 답하는 중입니다"}
        self._asking = True
        try:
            ctx = build_context(self, DATA_DIR, str(body.get("view") or ""))   # 엔진 상태를 읽으므로 같은 스레드에서 (가볍다)
            return await asker.ask(claude, str(body.get("q") or ""), ctx)
        finally:
            self._asking = False

    async def run_review(self, force: bool = False) -> dict:
        """지난 한 주 기록을 Claude 가 진단. 토요일 09:00 에 자동, 화면에서 '지금 진단'으로도."""
        import json as _json
        from datetime import datetime as _dt, timedelta as _td, timezone as _tz
        from backtest import ai_candidates
        from backtest.auto_tune import LOOKBACK, label
        from intel import review
        if getattr(self, "_review_running", False):
            return {"ok": False, "msg": "진단하는 중입니다"}
        self._review_running = True
        try:
            now = _dt.now(_tz(_td(hours=9)))
            since = (now - _td(days=7)).date().isoformat()
            self._extras_cache = None
            ex = self._extras()
            res: dict = {}
            for m, e in (getattr(self, "engines", {}) or {}).items():
                claude = getattr(getattr(e, "intel", None), "claude", None)
                if claude is None or not claude.ready:
                    res[m] = {"ok": False, "error": "Claude API 키가 없습니다 (설정 > AI·재료)"}
                    continue
                rows = e.db._query("""SELECT mode, entry_price, qty, net, reason FROM trades
                                      WHERE day>=? AND mode IN ('live','paper')""", (since,))
                c = self.cand_engines.get(m)
                if c is not None:
                    rows += [{**r, "mode": "cand"} for r in c.db._query(
                        "SELECT mode, entry_price, qty, net, reason FROM trades WHERE day>=? AND mode='paper'", (since,))]
                try:
                    mat = _json.loads((DATA_DIR / f"wf_matrix_{m.lower()}.json").read_text(encoding="utf-8")).get("matrix", {})
                except (OSError, ValueError):
                    mat = {}
                days = sorted({d for row in mat.values() for d in row})[-LOOKBACK:]
                top = sorted(({"name": label(k), "sum_pct": round(sum(r.get(d, 0) for d in days) * 100, 2)} for k, r in mat.items()),
                             key=lambda x: -x["sum_pct"])[:5]
                allowed = ai_candidates.build_brief(m, {}, {}, {}, {})["allowed"]
                data = review.build_input(m, rows, ex, top, e.auto_label(), allowed, ai_candidates.load(m).get("tried", []))
                r = await review.run(m, claude, data)
                res[m] = r
                if r.get("candidates"):
                    e._tune_wait = "AI 후보 검증"
                    e.log("info", "주간 AI 진단 후보 " + ", ".join(f"'{x['name']}'" for x in r["candidates"])
                          + ": 리플레이로 검증합니다 (통과해야만 사용)", "auto")
            body = {"at": now.isoformat(timespec="minutes"), "week": now.date().isoformat(), "since": since, "markets": res}
            (DATA_DIR / "ai_review.json").write_text(_json.dumps(body, ensure_ascii=False), encoding="utf-8")
            self._extras_cache = None
            ok = any(v.get("ok") for v in res.values())
            return {"ok": ok, "msg": "진단했습니다" if ok else "진단하지 못했습니다: " + "; ".join(
                f"{k} {v.get('error', '')}" for k, v in res.items()), **self._review_view()}
        finally:
            self._review_running = False

    def _next_view(self) -> dict:
        """대시보드 '다음 할 일': 자동 판단·조합 탐색·장기 모으기·동전주 분봉이 지금 어디까지 왔고 다음에 언제 하는지."""
        from backtest import explore
        from backtest.auto_tune import eta_text, queue_view
        rows = []
        eng = getattr(self, "engines", {}) or {}
        for m, e in eng.items():
            t = e.tuner
            if t is None:
                continue
            busy = bool(e._tune_task and not e._tune_task.done())
            pg = t.progress or {}
            if busy and getattr(e, "_exploring", False):
                v = explore.view(m)
                txt = f"조합 탐색 중 · 오늘 {v['today']}개 시험 · 교체 조건 통과 {v['passed']}개"
            elif busy:
                txt = (f"자동 판단 계산 중 · 남은 후보 {max(0, pg.get('total', 0) - pg.get('done', 0))}개"
                       + (f" · {eta_text(pg.get('eta_s'))}" if pg.get("eta_s") else "") if pg else "자동 판단 준비 중 (시세 받는 중)")
            else:
                v = explore.view(m)
                txt = (f"다음 자동 판단: 장 마감 뒤 · 지금 전략 {e.auto_label()}"
                       + (f" · 조합 탐색 오늘 {v['today']}개" if v.get("today") else ""))
            rows.append({"k": f"{e.prof.label} 단타", "t": txt, "busy": busy})
        kr = eng.get("KR")
        sv = getattr(kr, "saver", None)
        if sv is not None:
            v = sv.view()
            names = " · ".join(i["name"] for i in v["basket"] if i["weight"] > 0)
            rows.append({"k": "장기 모으기", "busy": False,
                         "t": (f"다음 매수: 거래일 10시 이후 · 하루 {int(v['amount']):,}원 · {names}" if v["on"]
                               else "멈춤 (장기 투자 탭에서 다시 시작)")})
        tr = getattr(self, "trend", None)
        for m in (("KR", "US") if tr is not None and getattr(self, "_shared", None) is not None else ()):
            try:
                v = tr.view(m)
            except Exception:  # noqa: BLE001
                continue
            held = [i["name"] for i in v["items"] if (i["live"] if v["mode"] == "live" else i["paper"])]
            rows.append({"k": f"{'국내' if m == 'KR' else '미국'} 중기 추세", "busy": False,
                         "t": (f"{'실거래' if v['mode'] == 'live' else '가상'} · " + (" · ".join(held) if held else "아직 없음")
                               + f" · 다음 맞춤 {v['next'][:7]} 첫 거래일")})
        pl = getattr(self, "penny", None)
        for m, e in ((getattr(pl, "engines", None) or {}).items() if pl is not None else []):
            c = getattr(e, "collected", None) or {}
            mat = e.tuner.load() if e.tuner is not None else {}
            nd = len({d for r in mat.values() for d in r})
            got = (f"오늘 {c['n']}종목 분봉 저장" if c.get("n") else "오늘 분봉 받는 중" if c.get("day") and c.get("n") is None
                   else "장 마감 뒤 오늘 분봉 저장")
            rows.append({"k": f"{e.prof.label} 동전주", "busy": c.get("n") is None and bool(c.get("day")),
                         "t": f"리플레이 기록 {nd}일 · {got}"})
        return {"rows": rows, "queue": queue_view()}

    async def handle_explore(self, body: dict) -> dict:
        """조합 탐색 켜기/끄기 (설정 파일에 저장, 바로 적용. 끄면 하던 조합까지만 하고 멈춤)."""
        on = bool(body.get("on"))
        try:
            set_env_value(ENV_PATH, "EXPLORE", "1" if on else "0")
        except OSError as e:
            return {"ok": False, "msg": f"저장 실패: {e}"}
        for st in [self.settings, *getattr(self, "settings_by_market", {}).values()]:
            st.explore = on
        for e in (getattr(self, "engines", {}) or {}).values():
            e.s.explore = on
        self._extras_cache = None
        return {"ok": True, "on": on}

    async def _review_tick(self) -> None:
        from datetime import datetime as _dt, timedelta as _td, timezone as _tz
        now = _dt.now(_tz(_td(hours=9)))
        if now.weekday() != 5 or now.hour < 9 or self._review_view().get("week") == now.date().isoformat():
            return
        if not self._review_view().get("key"):
            return
        await self.run_review()

    def _entry_slip(self, m: str, e, day: str) -> None:
        """실거래 매수 체결의 불리함을 시간대별로 쌓고(최근 30거래일), 나쁜 시간대를 정한다 (다음 장부터 진입 조건을 좁힘)."""
        import json as _json
        from execution.insights import entry_slip_day, strict_buckets
        path = DATA_DIR / f"entry_slip_{m.lower()}.json"
        try:
            body = _json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            body = {"days": {}}
        got = entry_slip_day(DATA_DIR / "journal" / f"{m.lower()}_live_{day}.jsonl", e.tz)
        if got:
            body.setdefault("days", {})[day] = got
        body["days"] = {d: body["days"][d] for d in sorted(body.get("days", {}))[-30:]}
        old = set(body.get("strict") or [])
        body["strict"], body["stats"] = strict_buckets(body["days"])
        path.write_text(_json.dumps(body, ensure_ascii=False), encoding="utf-8")
        if set(body["strict"]) != old:
            e.log("info", "체결이 나쁜 시간대 (다음 장부터 진입 조건 좁힘): " + (", ".join(body["strict"]) or "없음"), "risk")

    def _dq_record(self, m: str, e, day: str) -> None:
        """장 마감 뒤 하루 한 번: 실시간 시세 끊김, 보유 중 빈 1분봉, API 오류·한도 초과, 시계 차이 (최근 30일)."""
        import json as _json
        from execution.insights import bar_gaps
        path = DATA_DIR / "data_quality.json"
        try:
            body = _json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            body = {"days": []}
        rows = e.db._query("SELECT symbol, entry_time, exit_time FROM trades WHERE day=? AND mode='live'", (day,))
        prow = e.db._query("SELECT symbol, entry_time, exit_time FROM trades WHERE day=? AND mode='paper'", (day,))
        g_live = bar_gaps(DATA_DIR / "journal" / f"{m.lower()}_live_{day}.jsonl", rows)
        g_paper = bar_gaps(DATA_DIR / "journal" / f"{m.lower()}_paper_{day}.jsonl", prow)
        sh = self._shared
        errs = dict(getattr(sh, "err_counts", {}) or {})
        r429 = int(getattr(sh, "retry_429", 0) or 0)
        if sh is not None:                       # 공유 연결의 오류는 기록한 시장 몫으로 넘기고 비운다
            sh.err_counts, sh.retry_429 = {}, 0
        rec = {"day": day, "market": m, **e.dq_view(), "gaps_live": g_live, "gaps_paper": g_paper,
               "api_errors": errs, "api_429": r429}
        flags = []
        if rec["ws_down_s"] >= 60:
            flags.append(f"실시간 시세 {rec['ws_down_s'] // 60}분 끊김")
        miss = g_live["missing"] + g_paper["missing"]
        if miss >= 3:
            flags.append(f"보유 중 빈 1분봉 {miss}개")
        if sum(errs.values()) >= 20:
            flags.append(f"API 오류 {sum(errs.values())}회")
        lim = getattr(getattr(sh, "limiter", None), "hits429", None) or {}
        if sh is not None and lim:
            rec["api_429_by_group"] = dict(lim)
            sh.limiter.hits429 = {}
        if r429 >= 20:
            top = ", ".join(f"{g} {n}" for g, n in sorted(lim.items(), key=lambda x: -x[1])[:3])
            flags.append(f"한도 초과 대기 {r429}회" + (f" ({top}, 그 뒤 자동으로 속도 낮춤)" if top else ""))
        if rec["clock_skew"] is not None and abs(rec["clock_skew"]) > 3:
            flags.append(f"PC 시계 {rec['clock_skew']:+.1f}초")
        rec["flags"] = flags
        body["days"] = ([d for d in body.get("days", []) if not (d["day"] == day and d["market"] == m)] + [rec])[-60:]
        path.write_text(_json.dumps(body, ensure_ascii=False), encoding="utf-8")
        if flags:
            e.log("warn", "데이터 품질: " + " · ".join(flags) + " (페이퍼·실거래 차이가 크면 이 날을 먼저 의심)", "ws")

    async def _db_maintenance(self) -> None:
        """일요일(한국 시간) 한 번: 분봉 캐시 DB 를 압축(VACUUM)한다. 오래된 분봉은 이미 지우지만 파일 크기는 그대로라서.
        모든 시장이 쉬고 전략 계산도 안 돌 때만, 별도 스레드에서."""
        import sqlite3
        from datetime import datetime as _dt, timedelta as _td, timezone as _tz
        now = _dt.now(_tz(_td(hours=9)))
        eng = getattr(self, "engines", {}) or {}
        if now.weekday() != 6 or not eng:
            return
        if any(e._is_busy() or (e.tuner is not None and e.tuner.running) for e in eng.values()):
            return
        e0 = next(iter(eng.values()))
        week = now.date().isoformat()
        if e0.db.kv_get("db_vacuum_day", None, shared=True) == week:
            return
        e0.db.kv_set("db_vacuum_day", week, shared=True)
        paths = sorted({str(DATA_DIR / Path(e.s.db_path).name.replace(".sqlite3", "_cache.sqlite3")) for e in eng.values()})

        def run() -> list[str]:
            out = []
            for p in paths:
                fp = Path(p)
                if not fp.exists():
                    continue
                before = fp.stat().st_size
                con = sqlite3.connect(p, timeout=60)
                try:
                    con.execute("VACUUM")
                finally:
                    con.close()
                out.append(f"{fp.name} {before / 1e6:,.0f}MB → {fp.stat().st_size / 1e6:,.0f}MB")
            return out
        res = await asyncio.to_thread(run)
        if res:
            logging.getLogger("main").info("분봉 캐시 압축: " + " · ".join(res))

    def _today_card(self, m: str, e) -> dict:
        """전체 탭 '오늘 하루': 신호·막힌 이유·시장 잠금 시간(일지, 1분 캐시) + 실거래·페이퍼·후보 오늘 손익."""
        import time as _t
        from execution.insights import day_blocks
        day = e.day.isoformat()
        jf = DATA_DIR / "journal" / f"{m.lower()}_live_{day}.jsonl"
        cache = self.__dict__.setdefault("_today_cache", {})
        c = cache.get(m)
        if c is None or c[0] != day or _t.monotonic() - c[1] > 60:
            c = cache[m] = (day, _t.monotonic(), day_blocks(jf))
        jb = c[2]

        def side(x):
            if x is None:
                return None
            rows = [dict(r) for r in x.db.trades_for_day(x.day.isoformat())]       # 그 엔진 모드의 오늘 거래
            return {"n": len(rows), "net": sum(float(r.get("net") or 0) for r in rows), "held": len(x.pf.positions)}
        return {"day": day, "phase": e.phase.label, "signals": jb["signals"], "blocked": jb["blocked"],
                "block_top": jb["block_top"], "lock_min": jb["lock_min"], "live": side(e),
                "paper": side(self.paper_engines.get(m)), "cand": side(self.cand_engines.get(m)),
                "cand_label": ((self.cand_engines.get(m) or SimpleNamespace(cand=None)).cand or {}).get("label")}

    def _missed(self, m: str, day: str) -> None:
        """그날 막힌 매수 신호의 60분 뒤 가격을 쌓는다 (최근 30거래일). 기준이 너무 빡빡한지 보는 자료."""
        import json as _json
        from execution.insights import missed_day
        path = DATA_DIR / f"missed_{m.lower()}.json"
        try:
            body = _json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            body = {"recs": []}
        recs = missed_day(DATA_DIR / "journal" / f"{m.lower()}_live_{day}.jsonl", day)
        keep = [r for r in body.get("recs", []) if r.get("day") != day] + recs
        days = sorted({r["day"] for r in keep})[-30:]
        body["recs"] = [r for r in keep if r["day"] in days]
        path.write_text(_json.dumps(body, ensure_ascii=False), encoding="utf-8")

    def day_check_text(self, m: str, e, day: str) -> str:
        """장 마감 점검 한 통: 오늘 거래, 신호와 막힌 이유, 시장 잠금 시간, 막힌 신호 뒤 가격, 내일 전략."""
        import json as _json
        from execution.insights import day_blocks, missed_summary
        from core.market import fmt_money
        jb = day_blocks(DATA_DIR / "journal" / f"{m.lower()}_live_{day}.jsonl")
        rows = e.db._query("SELECT net FROM trades WHERE day=? AND mode='live'", (day,))
        net = sum(float(r["net"] or 0) for r in rows)
        lines = [f"[{e.prof.label}] 장 마감 점검 {day[5:].replace('-', '/')}",
                 f"거래: {len(rows)}회" + (f" · {fmt_money(m, net, True)}" if rows else " (안 삼)"),
                 f"신호: {jb['signals']}번 · 막힘 {jb['blocked']}번"
                 + (" (" + ", ".join(f"{k} {v}" for k, v in jb["block_top"]) + ")" if jb["block_top"] else "")]
        if jb["lock_min"]:
            lines.append(f"시장 잠금: 매매 시간 중 약 {jb['lock_min']}분")
        if jb["snap_top"]:
            lines.append("감시 후보가 걸린 이유: " + ", ".join(f"{k} {v}" for k, v in jb["snap_top"]))
        try:
            recs = [r for r in _json.loads((DATA_DIR / f"missed_{m.lower()}.json").read_text(encoding="utf-8")).get("recs", [])]
        except (OSError, ValueError):
            recs = []
        today = [r for r in recs if r["day"] == day]
        if today:
            lines.append("막힌 신호 60분 뒤: " + ", ".join(f"{r['name']} {r['close_after'] * 100:+.1f}%" for r in today[:5]))
        sm = missed_summary(recs)
        if sm and sm["days"] >= 5:
            for x in sm["rows"][:2]:
                lines.append(f"최근 {sm['days']}일 {x['block']} {x['n']}번: 목표 먼저 {x['target_first']} · 손절 먼저 {x['stop_first']}"
                             + (f" → {x['hint']}" if x["hint"] else ""))
        lines.append(f"내일 전략: {e.auto_label()}" + (" (다음 전략 계산 중)" if e.tuner is not None and e.tuner.running else ""))
        return "\n".join(lines)

    async def _day_check(self, m: str, e, day: str) -> None:
        if e.db.kv_get(f"day_check:{m}", None, shared=True) == day:
            return
        e.db.kv_set(f"day_check:{m}", day, shared=True)
        await self._tg_send("REPORT", [self.day_check_text(m, e, day)])

    def _stop_followup(self, m: str, e, day: str) -> None:
        """그날 손절한 거래(실거래·페이퍼)의 손절 뒤 60분 가격을 일지로 확인해 쌓는다 (최근 30거래일 보관)."""
        import json as _json
        from execution.insights import stop_followup_day
        path = DATA_DIR / f"stop_followup_{m.lower()}.json"
        try:
            body = _json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            body = {"recs": []}
        rows = e.db._query("""SELECT day, mode, symbol, name, entry_time, exit_time, entry_price, exit_price, reason
                              FROM trades WHERE day=? AND mode IN ('live','paper')""", (day,))
        recs = []
        for mode in ("live", "paper"):
            recs += stop_followup_day([r for r in rows if r["mode"] == mode], DATA_DIR / "journal" / f"{m.lower()}_{mode}_{day}.jsonl")
        keep = [r for r in body.get("recs", []) if r.get("day") != day] + recs
        days = sorted({r["day"] for r in keep})[-30:]
        body["recs"] = [r for r in keep if r["day"] in days]
        path.write_text(_json.dumps(body, ensure_ascii=False), encoding="utf-8")

    # ------------------------------------------------------------------ 12-23: 가상매매 단계 알림 · 허용 IP 아침 알림
    def _paper_stage_all(self) -> dict:
        """시장별 가상매매 단계 (실거래 옆 페이퍼, 전체가 페이퍼면 그 엔진)."""
        from engine import PAPER_CAPITAL
        from execution import shadow_compare as sc
        from execution.paper_stage import DEFAULT_SINCE, gate, market_stage
        out = {}
        for m, e in (getattr(self, "engines", {}) or {}).items():
            pe = (getattr(self, "paper_engines", {}) or {}).get(m) or (e if e.mode == "paper" else None)
            if pe is None:
                continue
            try:
                r = {"label": e.prof.label, **market_stage(pe.db, PAPER_CAPITAL.get(m, 0.0), DEFAULT_SINCE)}
                out[m] = gate(r, sc.summary(sc.load(m), "paper"))
            except Exception:  # noqa: BLE001
                first_warn(logging.getLogger("main"), "가상매매 단계 계산 실패 %s", m)
        self.paper_stage = out
        return out

    def _paper_text(self) -> str:
        from execution.paper_stage import text
        st = self._paper_stage_all()
        if not st:
            return "가상매매가 아직 켜지지 않았습니다."
        from execution.paper_stage import RULE_READY
        lock = "잠김" if _live_locked() else "풀림" if _live_locked() is False else ""
        return (f"가상매매 성적 (실거래 전환 기준 = '안정': {RULE_READY})\n" + "\n".join(text(v["label"], v) for v in st.values())
                + (f"\n실거래 잠금: {lock}" if lock else ""))

    async def _paper_stage_check(self) -> None:
        from execution.paper_stage import change_text, is_ready_change
        st = self._paper_stage_all()
        told = None
        for m, r in st.items():
            e = self.engines[m]
            pe = (getattr(self, "paper_engines", {}) or {}).get(m) or e
            told = pe.db.kv_get("paper_stage_told", None, shared=True)
            try:
                judge = e.auto_label() if getattr(e, "mode", "") == "live" else ""
            except Exception:  # noqa: BLE001
                judge = ""
            msg = change_text(r["label"], told, r, locked=_live_locked(), judge=judge)
            pe.db.kv_set("paper_stage_told", r["stage"], shared=True)
            if msg:
                logging.getLogger("main").warning(msg.replace("\n", " · "))
                # '안정'에 오르내리는 알림은 끌 수 없는 종류로 (12-26: 실거래를 켤지·계속할지와 이어지는 알림이라 놓치면 안 됨)
                await self._tg_send("PAPER_READY" if is_ready_change(told, r["stage"]) else "PAPER", [msg])

    async def _ip_morning(self, now) -> None:
        """허용 IP 차단이 이어지면 매일 아침 8시에 지금 공인 IP 와 바꾸는 방법을 텔레그램으로 (IP 는 기록에 남기지 않음)."""
        sh = getattr(self, "_shared", None)
        if sh is None or not getattr(sh, "ip_blocked", False):
            return
        day = now.date().isoformat()
        if not (8 <= now.hour < 11) or getattr(self, "_ip_morning_day", "") == day:
            return
        self._ip_morning_day = day
        sec = self.settings.secrets
        if not (self.settings.notify.telegram_enabled and sec.telegram_bot_token and sec.telegram_chat_id):
            return                                    # 텔레그램이 없으면 보내지 않는다 (IP 를 기록에 남기지 않게)
        ip = await public_ip()
        logging.getLogger("main").warning("허용 IP 차단이 이어지고 있습니다. 토스 WTS 에서 허용 IP 를 바꿔 주세요 (텔레그램으로 지금 공인 IP 를 보냈습니다)")
        await self._tg_send("IP_BLOCKED", [
            "토스 허용 IP 차단이 계속되고 있습니다\n"
            + (f"지금 이 PC 의 공인 IP: {ip}\n" if ip else "")
            + "토스증권 WTS > 설정 > Open API > 허용 IP 에 위 주소를 넣고, 앱 설정 > 토스 허용 IP 에도 같은 주소를 넣어 주세요.\n"
              "그 전까지 시세 조회·가상 매매·장기 모으기가 모두 멈춰 있습니다."])

    async def _watch_loop(self) -> None:
        """5분마다: 허용 IP 아침 알림, 30분마다: 가상매매 단계."""
        from datetime import datetime
        from execution.toss_ledger import KST
        await asyncio.sleep(120)
        n = 0
        while True:
            try:
                now = datetime.now(KST)
                await self._ip_morning(now)
                if n % 6 == 0:
                    await self._paper_stage_check()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                logging.getLogger("main").warning("감시 작업 실패", exc_info=True)
            n += 1
            await asyncio.sleep(300)

    async def _tg_send(self, kind: str, msgs: list[str]) -> None:
        """텔레그램 한 번 보내기 (연결돼 있을 때만)."""
        if not msgs or not self.settings.secrets.telegram_bot_token or self.settings.mode not in ("paper", "live"):
            return
        from notify.telegram import Notifier
        n = Notifier(self.settings, self.settings.mode)
        try:
            for m in msgs:
                await n.send(kind, m, 0)
        finally:
            await n.close()

    async def _send_asset_alerts(self) -> None:
        msgs, self.assets.alerts = self.assets.alerts, []
        await self._tg_send("ASSET", msgs)

    async def _session(self, mode: str, secrets: dict) -> str | None:
        """한 모드로 엔진을 띄우고 종료/모드 전환을 기다린다. 전환이면 새 모드를 돌려준다."""
        self._switch_to = None
        self._switch_evt = asyncio.Event()
        ip_note = await check_public_ip(secrets.get("allowed_ip", "")) if mode in ("paper", "live") else ""
        shared = None
        if mode in ("paper", "live"):
            # 국내·미국 엔진이 공유하는 토스 클라이언트 (실거래면 주문도 이 클라이언트로)
            shared = TossClient(self.settings, trading_enabled=(mode == "live"))
            shared.alert_gate = AlertGate(DATA_DIR / "alert_state.json")   # 껐다 켜도 같은 차단을 다시 알리지 않게
        self.engines = {}
        for m, s in self.settings_by_market.items():
            # 시장별 모드: 실거래 중에도 미국은 페이퍼로 돌릴 수 있다 (운용 금액이 작을 때 기록만 쌓기)
            s.mode = "paper" if (mode == "live" and m == "US" and getattr(self, "us_paper", False)) else mode
            if shared is None:
                self.engines[m] = Engine(s)
            else:
                self.engines[m] = Engine(s, md=shared, trading=shared if s.mode == "live" else None)
        self._shared = shared
        if shared is not None:
            kr = self.engines.get("KR")
            shared.limiter._is_peak = kr._is_peak if kr else (lambda: False)
        for m, e in self.engines.items():
            others = [x for k, x in self.engines.items() if k != m]
            e.others_busy = (lambda others=others: any(x._is_busy() for x in others))
            e.on_cash_changed = self._alloc_wake.set
            if e.tuner is not None:
                e.tuner.busy = e.others_busy             # 계산 중에 다른 시장이 열리면 그 사이 멈춘다
        if ip_note:
            for e in self.engines.values():
                e.status_msg = ip_note
                e.risk.auto_hold = "허용 IP 불일치"
            logging.getLogger("main").warning(ip_note)
        self.ui.attach(self.engines)
        for e in self.engines.values():
            await e.start()
            if ip_note:
                e.status_msg = ip_note
        if ip_note and toss_accepts(shared):
            for e in self.engines.values():
                if e.risk.auto_hold == "허용 IP 불일치":
                    e.risk.auto_hold = ""
                    e.status_msg = ""
            logging.getLogger("main").warning("공인 IP 조회값은 저장한 허용 IP 와 다르지만 토스가 이 PC 접속을 받아들여 "
                                              "신규 진입을 그대로 허용합니다")
        self._engines_up = True
        # 페이퍼는 항상 켠다: 실거래로 도는 시장마다 옆에 가상 매매 엔진 (알고리즘 개선용 기록). 꺼지면 5분마다 다시 켠다
        await self._ensure_paper()
        keeper = asyncio.create_task(self._paper_keeper())
        from notify.telegram_control import TelegramControl
        sec = next(iter(self.settings_by_market.values())).secrets
        tg = self._tg = self._tg_wire(TelegramControl(sec.telegram_bot_token, sec.telegram_chat_id, self.engines))
        for _e in self.engines.values():          # 내 주식 손절 확인: 그때그때 지금 텔레그램으로
            if getattr(_e, "my", None) is not None:
                _e.my.propose = self._my_propose
        if tg.enabled and mode in ("paper", "live"):
            tg.start()
            await tg.reply(f"단타봇이 {MODE_KO[mode]} 모드로 시작됐습니다. /help 로 원격 명령을 볼 수 있습니다.\n"
                           + tg.status_text())
        keep = KeepAwake()
        keep.on()
        from core.loop_watch import LoopWatch
        self.loop_watch = LoopWatch()
        self.loop_watch.start(asyncio.get_running_loop())
        wake = asyncio.create_task(watch_sleep_resume(self.engines, shared, watch=self.loop_watch))
        stop_t = asyncio.create_task(self._stop_evt.wait())
        sw_t = asyncio.create_task(self._switch_evt.wait())
        await asyncio.wait({stop_t, sw_t}, return_when=asyncio.FIRST_COMPLETED)
        stop_t.cancel()
        sw_t.cancel()
        wake.cancel()
        self.loop_watch.stop()
        keep.off()
        keeper.cancel()
        await (self._tg or tg).stop()
        self._tg = None
        self.ui.attach({})
        await self.penny.stop_all()
        for m in list(self.cand_engines):
            await self._stop_cand(m)
        for m in list(self.paper_engines):
            await self._stop_paper(m)
        for e in self.engines.values():
            await e.stop()
        if shared is not None:
            await shared.close()
        self._shared = None
        if self._stop_evt.is_set() or not self._switch_to:
            return None
        new = self._switch_to
        self.settings_by_market = {m: load_settings(new, market=m) for m in self.settings_by_market}
        self.settings = next(iter(self.settings_by_market.values()))
        for s in self.settings_by_market.values():
            for k in ("client_id", "client_secret", "account_seq", "telegram_bot_token", "telegram_chat_id", *INTEL_KEYS):
                if secrets.get(k):
                    setattr(s.secrets, k, secrets[k])
        logging.getLogger("main").warning("모드 전환: %s → %s", mode, new)
        win = getattr(self, "_win", None)
        if win is not None:
            try:
                win.set_title(f"단타봇 · {MODE_KO[new]}")
            except Exception:  # noqa: BLE001
                pass
        return new

    async def _post_update_check(self) -> None:
        """업데이트 직후 시작 점검. 통과하면 .ok (업데이트 배치가 지켜보기를 끝냄), 코드 문제면 .bad (배치가 이전 버전으로 되돌림).
        토스 연결 실패 같은 네트워크 문제는 버전 탓이 아니라 되돌리지 않는다."""
        u = self.updater
        pend = u.pending()
        to = str(pend.get("to") or "")
        lg = logging.getLogger("main")
        if u.notice and (not to or to != u.build):   # 지난 업데이트가 되돌려졌거나 설치가 안 끝남 → 텔레그램에도 (엔진이 켜진 뒤)
            for _ in range(180):
                if self._engines_up or self._stop_evt.is_set():
                    break
                await asyncio.sleep(1)
            try:
                await self._tg_send("UPDATE", [u.notice])
            except Exception:  # noqa: BLE001
                first_warn(lg, "업데이트 되돌림 알림 실패")
            return
        if not to or to != u.build:
            return
        for _ in range(180):                         # 엔진이 켜질 때까지 최대 3분
            if self._engines_up or self._stop_evt.is_set():
                break
            await asyncio.sleep(1)
        if not self._engines_up:
            lg.warning("업데이트 뒤 3분 안에 엔진이 켜지지 않았습니다 (연결 대기일 수 있어 되돌리지 않음)")
            return
        await asyncio.sleep(20)                      # 엔진 루프가 바로 죽지 않는지 잠깐 지켜봄
        bad = [i for i in (self.issues or []) if i.startswith(("설치 파일", "구성 요소", "화면 파일"))]
        for m, e in (getattr(self, "engines", {}) or {}).items():
            for t in list(getattr(e, "_tasks", []) or []):
                if t.done() and not t.cancelled() and t.exception() is not None:
                    bad.append(f"{m} 엔진 오류: {type(t.exception()).__name__}")
                    break
        if bad:
            why = " · ".join(bad)[:200]
            lg.error("업데이트 시작 점검 실패: %s (이전 버전 v%s 로 되돌립니다)", why, pend.get("from"))
            u.mark_health(to, False, why)
            return
        u.mark_health(to, True)
        u.clear_pending()
        n = u.prune()
        lg.info("업데이트 시작 점검 통과 (v%s)%s", to, f" · 오래된 설치 파일 {n}개 정리" if n else "")
        # 12-25: 텔레그램으로 설치했으면 PC 앞에 없으니 끝났는지 알 수 없다 → 다시 켜지고 점검을 통과하면 한 번 알림
        # (앱 화면에서 직접 누른 업데이트는 눈앞에서 다시 켜지므로 보내지 않는다)
        auto = self._flag_take("auto.flag", 7 * 86400)
        if self._flag_take("tg.flag", 7 * 86400) or auto:
            li = u.latest if isinstance(getattr(u, "latest", None), dict) else {}
            notes = " ".join(str(li.get("notes") or "").split())[:300] if str(li.get("version") or "") == to else ""
            try:
                await self._tg_send("UPDATE", [f"v{to} 로 {'자동 ' if auto else ''}업데이트했습니다 (이전 v{pend.get('from') or '?'})\n"
                                               "다시 켜져서 시작 점검을 통과했습니다. 매매 기록과 보유는 그대로 이어집니다."
                                               + (f"\n바뀐 점: {notes}" if notes else "")])
            except Exception:  # noqa: BLE001
                first_warn(lg, "업데이트 결과 알림 실패")

    async def _cleanup_loop(self) -> None:
        """찌꺼기 파일 정리 (core/cleanup.py): 켜진 뒤 3분, 그 뒤 하루 한 번. 업데이트 진행 중엔 건너뜀.
        12-25: 하루를 통째로 자던 것을 한 시간마다 깨어 '마지막 정리 뒤 23시간이 지났나'를 보게 바꿨다 (PC 에서 둘째 날 정리가
        돌았는지 기록으로 알 수 없었다. 정리가 실패하면 이제 경고로 남긴다)."""
        await asyncio.sleep(self._startup_delay(180))
        last = 0.0
        while True:
            if time.time() - last >= 23 * 3600:
                last = time.time()
                try:
                    # 12-25: 예전엔 __import__("core.cleanup") 로 불러서 exe 를 만들 때 이 파일이 들어가지 않았다
                    # (빌드 도구는 글자로 적은 모듈 이름을 못 본다) → 설치본에서는 12-11 부터 정리가 한 번도 돌지 않았다
                    from core import cleanup
                    u = self.updater
                    st = await asyncio.to_thread(cleanup.run, u.build, str((u.latest or {}).get("version") or ""))
                    logging.getLogger("main").debug("찌꺼기 정리: %s", st)
                except Exception:  # noqa: BLE001 — 정리 실패는 매매와 무관
                    logging.getLogger("main").warning("찌꺼기 정리 실패", exc_info=True)
            await asyncio.sleep(3600)

    def _startup_delay(self, seconds: float) -> float:
        """켜진 뒤 주기 작업(정리·백업·상태 기록)을 처음 돌리기까지 기다릴 시간.
        빌드 검사(tools/smoke_exe.py)가 빌드한 exe 를 데모로 잠깐 켜 볼 때는 12초로 줄여, 그 짧은 시간 안에 이 작업들이
        Windows 설치본에서 실제로 한 번씩 도는지 본다. 데모 모드이고 DAYTRADE_SMOKE 환경 변수가 있을 때만 줄인다."""
        import os
        st = getattr(self, "settings", None)
        if getattr(st, "mode", "") == "demo" and os.environ.get("DAYTRADE_SMOKE"):
            return min(float(seconds), 12.0)
        return float(seconds)

    VITALS_FIRST_S = 600               # 켜진 뒤 10분에 한 번 (기준값), 그 뒤 한 시간마다
    VITALS_EVERY_S = 3600

    async def _vitals_loop(self) -> None:
        """프로그램 상태 한 줄을 한 시간마다 남긴다 (core/vitals.py): 메모리·핸들·스레드·작업 수·루프 지연.
        며칠씩 켜 두는 동안 새는 것이 있는지 기록으로 견줘 볼 수 있게."""
        from core import vitals
        await asyncio.sleep(self._startup_delay(self.VITALS_FIRST_S))
        while True:
            try:
                logging.getLogger("main").info(vitals.line(vitals.snapshot(getattr(self, "loop_watch", None))))
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                first_warn(logging.getLogger("main"), "프로그램 상태 기록 실패")
            await asyncio.sleep(self.VITALS_EVERY_S)

    # ------------------------------------------------------------------ 매일 백업 · PC 운영 설정 (12-25)
    async def _backup_loop(self) -> None:
        """매매 기록·설정 백업 (core/backup.py): 하루 한 번 국내 장이 끝난 뒤. 기록 DB 안의 오래된 스캐너 분봉 캐시도 같이 정리."""
        lg = logging.getLogger("main")
        await asyncio.sleep(self._startup_delay(240))
        try:
            from core import autostart
            if await asyncio.to_thread(autostart.heal):
                lg.info("Windows 자동 실행 항목을 지금 설치 위치에 맞게 고쳤습니다")
            if self.settings.mode in ("paper", "live"):
                await self._autostart_ask()
        except Exception:  # noqa: BLE001
            first_warn(lg, "자동 실행 항목 확인 실패")
        while True:
            try:
                await self._backup_step()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 — 백업 실패는 매매와 무관
                lg.warning("매매 기록 백업 실패", exc_info=True)
            await asyncio.sleep(1800)

    async def _backup_step(self) -> None:
        from core import backup
        lg = logging.getLogger("main")
        if self.settings.mode not in ("paper", "live"):
            return
        if backup.due(DATA_DIR):
            info = await asyncio.to_thread(backup.run, DATA_DIR, self.updater.build)
            lg.info("매매 기록 백업: %s (%.0fKB, 기록 DB %d개 · 상태 파일 %d개%s)", info["name"], info["size"] / 1024,
                    len(info["db"]), len(info["state"]), f" · 못 담은 것 {len(info['skipped'])}개" if info["skipped"] else "")
        # 기록 DB 안의 오래된 스캐너 분봉 정리: 하루 한 번, 모든 장이 닫혀 있을 때만 (엔진이 기록을 쓰는 시간과 겹치지 않게)
        day = time.strftime("%Y-%m-%d")
        if getattr(self, "_upkeep_day", "") != day and self._markets_closed():
            self._upkeep_day = day
            gone = await asyncio.to_thread(backup.upkeep, DATA_DIR)
            if gone:
                lg.info("기록 DB 의 오래된 스캐너 분봉 %s줄 정리 (45일 지난 것)", f"{gone:,}")

    async def _tg_autostart_on(self) -> str:
        from core import autostart
        ok, msg = await asyncio.to_thread(autostart.enable)
        if ok:
            logging.getLogger("main").info("Windows 자동 실행 켬 (텔레그램에서 수락, 트레이에서 시작)")
        return msg + (" (앱 설정 > PC 운영에서 끌 수 있습니다)" if ok else "")

    async def _tg_autostart_later(self) -> str:
        return "켜지 않았습니다. 앱 설정 > PC 운영에서 언제든 켤 수 있습니다."

    async def _autostart_ask(self) -> bool:
        """Windows 를 켤 때 자동 실행을 켤지 텔레그램으로 한 번만 묻는다 (시스템 설정이라 알아서 켜지 않는다)."""
        from config.settings import _env
        from core import autostart
        tg = getattr(self, "_tg", None)
        if tg is None or not tg.enabled or _env("AUTOSTART_ASKED", False, bool):
            return False
        st = await asyncio.to_thread(autostart.state)
        if not st.get("supported"):
            return False
        if st.get("on"):                                  # 이미 켜져 있으면 물을 것이 없다
            set_env_value(ENV_PATH, "AUTOSTART_ASKED", "1")
            return False
        if getattr(tg, "resolver", None) is None:
            tg.resolver = self._tg_resolve
        ok = bool(await tg.propose(
            "🖥 Windows 를 켤 때 단타봇을 자동으로 실행할까요?\n"
            "PC 를 다시 켠 뒤 앱을 켜지 않으면 그동안 가상 매매 기록이 비게 됩니다. 켜 두면 로그인할 때 창 없이 트레이에서 조용히 시작합니다.\n"
            "앱 설정 > PC 운영에서 언제든 바꿀 수 있습니다.",
            self._tg_autostart_on, self._tg_autostart_later, "나중에", ttl_s=7 * 86400, key="autostart", accept_label="켜기"))
        if ok:
            set_env_value(ENV_PATH, "AUTOSTART_ASKED", "1")
        return ok

    async def handle_pc(self, body: dict) -> dict:
        """설정 > PC 운영: 자동 업데이트 · Windows 를 켤 때 자동 실행 · 백업."""
        from core import autostart, backup
        act = str((body or {}).get("action", "status"))
        ok, msg = True, ""
        lg = logging.getLogger("main")
        if act == "auto_update":
            on = bool(body.get("on"))
            set_env_value(ENV_PATH, "AUTO_UPDATE", "1" if on else "0")
            msg = ("새 버전이 나오면 실거래 잠금 중이고 장이 닫혀 있고 PC 를 안 쓰는 동안 알아서 설치합니다" if on
                   else "새 버전은 알림만 하고, 설치는 직접 누를 때만 합니다")
            lg.info("자동 업데이트 %s", "켬" if on else "끔")
        elif act == "autostart":
            on = bool(body.get("on"))
            ok, msg = await asyncio.to_thread(autostart.enable if on else autostart.disable)
            if ok:
                lg.info("Windows 자동 실행 %s", "켬 (트레이에서 시작)" if on else "끔")
        elif act == "backup":
            try:
                info = await asyncio.to_thread(backup.run, DATA_DIR, self.updater.build)
                msg = f"백업했습니다: {info['name']} ({info['size'] / 1024:.0f}KB)"
                lg.info("매매 기록 백업(직접): %s", info["name"])
            except Exception as e:  # noqa: BLE001
                ok, msg = False, f"백업하지 못했습니다 ({type(e).__name__})"
                lg.warning("매매 기록 백업 실패", exc_info=True)
        return {"ok": ok, "msg": msg, "auto_update": self._auto_update_on(), "auto_why": self.__dict__.get("_auto_why", ""),
                "installable": bool(self.updater.installable), "autostart": autostart.state(), "backup": backup.status(DATA_DIR)}

    # ------------------------------------------------------------------ 자동 업데이트 (12-25 사용자 승인)
    # 조건을 모두 채울 때만 알아서 설치한다: 실거래 잠금 중 · 모든 장이 닫힘 · 설치 파일을 받아 둠 · PC 를 10분 넘게 안 씀.
    # 화면만 바뀐 업데이트(다시 켜지 않음)는 매매와 무관하므로 PC 를 안 쓰는 동안이면 장중에도 적용한다.
    AUTO_IDLE_S = 600
    AUTO_RETRY_S = 6 * 3600           # 설치가 안 되면 6시간 뒤에 다시
    AUTO_MAX_TRIES = 3                # 같은 버전을 세 번 시도해도 안 되면 그만둔다 (텔레그램 안내로 넘김)
    AUTO_NOTICE_WAIT_S = 12 * 3600    # 자동 업데이트가 켜져 있으면 새 버전 텔레그램 안내는 12시간 미룬다 (그 안에 알아서 설치되므로)

    @staticmethod
    def _auto_update_on() -> bool:
        from config.settings import _env
        return bool(_env("AUTO_UPDATE", True, bool))

    def _markets_closed(self) -> bool:
        """모든 시장이 장 밖인가. 개장 준비(개장 20분 전)부터 종가 단일가까지는 장으로 본다."""
        from core.clock import Phase
        eng = list((getattr(self, "engines", {}) or {}).values())
        if not eng:
            return False
        for e in eng:
            try:
                if e.schedule.phase(e.clock.now()) not in (Phase.CLOSED, Phase.AFTER):
                    return False
            except Exception:  # noqa: BLE001
                return False
        return True

    def _auto_update_why_not(self, idle: float | None = None, now: float | None = None) -> str:
        """지금 알아서 설치하면 안 되는 이유. '' 이면 설치한다."""
        u = self.updater
        if not self._auto_update_on():
            return "자동 업데이트 꺼짐"
        if not (u.available and u.installable):
            return "새 버전 없음"
        if getattr(self, "_upd_installing", False) or getattr(self, "_upd_busy", False):
            return "설치 중"
        ver = str((u.latest or {}).get("version") or "")
        if not u.ui_only:
            if not live_lock().on:
                return "실거래 잠금이 풀려 있어 직접 누를 때만 설치"
            if not self._markets_closed():
                return "장이 열려 있음"
            if str(getattr(u, "prefetched", "")) != ver:
                return "설치 파일을 받는 중"
        if idle is None:
            if not getattr(self, "_in_tray", False):
                return "PC 를 쓰는 중인지 알 수 없음"
        elif idle < self.AUTO_IDLE_S:
            return "PC 사용 중"
        # 시도 기록은 파일에 남긴다: 설치가 안 된 채 다시 켜지면(설치 프로그램이 안 돌았을 때) 켜질 때마다 또 시도하는 일을 막는다
        told = self._upd_told()
        if told.get("auto_ver") == ver:
            if int(told.get("auto_n") or 0) >= self.AUTO_MAX_TRIES:
                return "자동 설치를 여러 번 했지만 되지 않아 직접 설치를 기다림"
            if (now or time.time()) - float(told.get("auto_at") or 0.0) < self.AUTO_RETRY_S:
                return "조금 전에 시도함"
        return ""

    def _auto_tried_mark(self, ver: str) -> None:
        d = self._upd_told()
        n = int(d.get("auto_n") or 0) + 1 if d.get("auto_ver") == ver else 1
        try:
            p = self._upd_file("told.json")
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(json.dumps({**d, "auto_ver": ver, "auto_at": time.time(), "auto_n": n}), encoding="utf-8")
        except OSError:
            pass

    async def _auto_update_step(self) -> bool:
        from core.idle import idle_seconds
        idle = idle_seconds()
        why = self._auto_update_why_not(idle)
        self._auto_why = why
        if why:
            return False
        u = self.updater
        ver = str((u.latest or {}).get("version") or "")
        self._auto_tried_mark(ver)
        lg = logging.getLogger("main")
        lg.warning("자동 업데이트: v%s 을 설치합니다 (%s · PC 미사용 %s)", ver,
                   "화면만 바뀜" if u.ui_only else "실거래 잠금 중 · 장 닫힘", f"{int(idle // 60)}분" if idle is not None else "트레이")
        ui_only = bool(u.ui_only)
        if not ui_only:
            self._flag_write("auto.flag")                 # 다시 켜진 뒤 '자동으로 업데이트했습니다'를 알린다
            if not getattr(self, "_in_tray", False):
                self._flag_write("min.flag")              # 창이 열려 있었으면 다시 켜진 뒤 작업 표시줄로 내려 둔다
        r = await self.handle_update(True)
        if not r.get("ok") or r.get("pending"):
            self._flag_take("auto.flag", 0)
            self._flag_take("min.flag", 0)
            self._upd_pending = False
            lg.warning("자동 업데이트를 하지 못했습니다: %s", r.get("msg") or "")
            return False
        if ui_only:
            await self._tg_send("UPDATE", [f"v{ver} 화면 업데이트를 자동으로 적용했습니다 (다시 켜지 않음, 매매는 그대로)"
                                           + (f"\n바뀐 점: {' '.join(str((u.latest or {}).get('notes') or '').split())[:300]}"
                                              if (u.latest or {}).get("notes") else "")])
        return True

    async def _update_loop(self) -> None:
        last = 0.0
        while True:
            if time.monotonic() - last >= 10 * 60:     # 10분마다 새 버전 확인 (화면에 안내만, 설치는 사용자가 누름)
                last = time.monotonic()
                await self.updater.check()
                ver = (self.updater.latest or {}).get("version")
                if self.updater.available and ver != getattr(self, "_upd_logged", None):
                    self._upd_logged = ver              # 같은 버전은 한 번만 (예전엔 10분마다 같은 줄)
                    logging.getLogger("main").info("새 버전 %s 이 있습니다 (현재 %s)%s", ver, self.updater.current,
                                                   " · 화면만 바뀜 (다시 켜지 않고 적용)" if self.updater.ui_only else "")
                await self.updater.prefetch()          # 설치 파일 미리 받아 두기 (누르면 받는 시간 없이 바로 설치)
                try:
                    await self._update_notice()
                except Exception:  # noqa: BLE001
                    logging.getLogger("main").warning("새 버전 텔레그램 안내 실패", exc_info=True)
            # 사용자가 '보유 정리 후 설치'로 예약했으면: 보유가 없거나 장이 끝나면 그때 설치
            if getattr(self, "_upd_pending", False) and not self._held_in_market():
                self._upd_pending = False
                logging.getLogger("main").info("예약한 업데이트를 설치합니다 (보유 없음 또는 장 마감)")
                await self.handle_update(True, now=True)
            try:
                await self._auto_update_step()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                logging.getLogger("main").warning("자동 업데이트 확인 실패", exc_info=True)
            await asyncio.sleep(30)

    # ------------------------------------------------------------------ 텔레그램으로 업데이트 (12-25)
    # PC 가 1.1.168 인 채 이틀 동안 1.1.169~171 이 설치되지 않았다: 새 버전은 앱 화면을 열어야만 보였고, 그동안
    # 고친 것(관망일에도 가상 매매 계속)이 적용되지 않아 가상 매매가 0건이었다 → 텔레그램으로 알리고 버튼으로 설치
    UPD_REMIND_S = 24 * 3600          # 같은 버전은 하루에 한 번만 다시 알림
    UPD_GAP_S = 3 * 3600              # 새 버전이 잇달아 나와도 3시간에 한 번

    @staticmethod
    def _upd_file(name: str):
        from core.updater import upd_dir
        return upd_dir() / name

    def _upd_told(self) -> dict:
        try:
            d = json.loads(self._upd_file("told.json").read_text(encoding="utf-8"))
            return d if isinstance(d, dict) else {}
        except (OSError, ValueError):
            return {}

    def _upd_told_save(self, ver: str, at: float) -> None:
        try:
            p = self._upd_file("told.json")
            p.parent.mkdir(parents=True, exist_ok=True)
            old = self._upd_told()
            keep = {k: old[k] for k in ("seen_ver", "seen_at", "auto_ver", "auto_at", "auto_n") if k in old}
            p.write_text(json.dumps({**keep, "ver": ver, "at": at}), encoding="utf-8")
        except OSError:
            pass

    def _upd_first_seen(self, ver: str, now: float) -> float:
        """이 버전을 처음 본 때 (없으면 지금으로 적어 둔다)."""
        d = self._upd_told()
        if d.get("seen_ver") == ver and d.get("seen_at"):
            return float(d["seen_at"])
        try:
            p = self._upd_file("told.json")
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(json.dumps({**d, "seen_ver": ver, "seen_at": now}), encoding="utf-8")
        except OSError:
            pass
        return now

    def _auto_will_handle(self, ver: str, now: float) -> bool:
        """자동 업데이트가 곧 알아서 설치할 것으로 보여 텔레그램 안내를 미뤄도 되나 (처음 본 뒤 12시간까지)."""
        if not self._auto_update_on() or not live_lock().on:
            return False
        told = self._upd_told()
        if told.get("auto_ver") == ver and int(told.get("auto_n") or 0) >= self.AUTO_MAX_TRIES:
            return False                                  # 자동 설치가 거듭 안 됐으면 바로 알린다
        return now - self._upd_first_seen(ver, now) < self.AUTO_NOTICE_WAIT_S

    def _update_text(self) -> str:
        u = self.updater
        li = u.latest or {}
        notes = " ".join(str(li.get("notes") or "").split())[:300]
        held = self._held_in_market()
        return (f"🆕 새 버전 v{li.get('version')} 이 나왔습니다 (지금 v{u.current})"
                + (f"\n바뀐 점: {notes}" if notes else "")
                + ("\n화면만 바뀐 업데이트라 다시 켜지 않고 적용됩니다." if u.ui_only else
                   "\n'지금 업데이트'를 누르면 프로그램이 1~2분 뒤 다시 켜집니다. 가상 매매 기록과 보유는 그대로 이어집니다.")
                + (f"\n지금 장중 실제 보유 {held}종목이 있어, 누르면 보유가 정리되거나 장이 끝난 뒤에 설치합니다." if held else ""))

    def _update_due(self, ver: str, now: float, hour: int) -> bool:
        """지금 새 버전을 알릴 때인가: 밤(23~8시)에는 쉬고, 같은 버전은 하루 한 번, 다른 버전도 3시간에 한 번."""
        if not 8 <= hour < 23:
            return False
        told = self._upd_told()
        gap = now - float(told.get("at") or 0.0)
        return gap >= (self.UPD_REMIND_S if told.get("ver") == ver else self.UPD_GAP_S)

    async def _update_notice(self, force: bool = False) -> bool:
        """새 버전이 있으면 텔레그램에 '지금 업데이트' 버튼을 보낸다. force: /update 로 직접 물었을 때 (시간·간격을 보지 않음)."""
        u = self.updater
        tg = getattr(self, "_tg", None)
        if tg is None or not tg.enabled or not (u.available and u.installable):
            return False
        from notify.mute import muted
        ver = str((u.latest or {}).get("version") or "")
        if not force:
            from datetime import datetime
            from execution.toss_ledger import KST
            if muted("UPDATE") or getattr(self, "_upd_installing", False) or self._auto_will_handle(ver, time.time()) \
                    or not self._update_due(ver, time.time(), datetime.now(KST).hour):
                return False
        if getattr(tg, "resolver", None) is None:
            tg.resolver = self._tg_resolve
        # 버튼은 누르는 순간의 최신 버전을 설치하므로 오래 살려 둔다 (기본 하루 → 7일. 다음 날 다시 알릴 때까지 '지난 제안'이 되지 않게)
        ok = bool(await tg.propose(self._update_text(), self._tg_update_accept, self._tg_update_later, "나중에",
                                   ttl_s=7 * 86400, key="upd", accept_label="지금 업데이트"))
        if ok:
            self._upd_told_save(ver, time.time())
            logging.getLogger("main").info("새 버전 v%s 을 텔레그램으로 알렸습니다 (지금 업데이트 버튼)", ver)
        return ok

    async def _tg_update_cmd(self) -> str:
        """/update · 메뉴 '업데이트 확인'."""
        u = self.updater
        await u.check()
        if u.error:
            return u.error
        if not u.available:
            return f"이미 최신 버전입니다 (지금 v{u.current})"
        if not u.installable:
            return f"새 버전 v{(u.latest or {}).get('version')} 이 있지만, 설치형(Windows)에서만 자동으로 업데이트할 수 있습니다"
        return "" if await self._update_notice(force=True) else "새 버전 안내를 보내지 못했습니다. 잠시 뒤 다시 /update 를 보내 주세요."

    async def _tg_update_accept(self) -> str:
        self._upd_close_delay = 4.0                       # 이 답장이 텔레그램에 도착한 뒤에 꺼지도록 조금 늦게 닫는다
        try:
            r = await self.handle_update(True)
        finally:
            if not getattr(self, "_upd_installing", False):
                self._upd_close_delay = 1.0
        if r.get("ok") and not r.get("reload"):
            self._flag_write("tg.flag")                   # 다시 켜진 뒤 결과를 텔레그램으로 알려 준다 (_post_update_check)
        return str(r.get("msg") or ("업데이트를 시작했습니다" if r.get("ok") else "업데이트하지 못했습니다"))

    async def _tg_update_later(self) -> str:
        return "지금은 설치하지 않습니다. /update 를 보내면 언제든 버튼이 다시 옵니다 (내일 한 번 더 알려 드립니다)."

    def _held_in_market(self) -> int:
        """장중에 실제로 들고 있는 종목 수 (업데이트 재시작 동안 손절 감시가 멈추면 안 되는 경우)."""
        n = 0
        for e in (getattr(self, "engines", {}) or {}).values():
            try:
                if e.mode == "live" and e.pf.positions and e._is_market_hours():
                    n += len(e.pf.positions)
            except Exception:  # noqa: BLE001
                pass
        return n

    async def handle_update(self, apply: bool, refresh: bool = False, now: bool = False, force: bool = False) -> dict:
        u = self.updater
        if not apply:
            if refresh:
                await u.check()
            return {**u.status(), "pending": bool(getattr(self, "_upd_pending", False)),
                    "auto": self._auto_update_on(), "auto_why": self.__dict__.get("_auto_why", "")}
        if getattr(self, "_upd_installing", False) or getattr(self, "_upd_busy", False):
            # 12-10: 같은 설치가 1초 사이 두 번 눌려 두 번 시작됐다. 예전 표시는 버전 확인(네트워크)을 기다린 '뒤'에 켜져
            # 두 번째 누름도 통과했다 → 기다리기 전에 바로 표시 (두 번째 설치가 첫 설치를 지우다 멈춰 설치가 깨졌다)
            return {**u.status(), "ok": True, "msg": "이미 업데이트를 진행 중입니다. 잠시만 기다려 주세요."}
        self._upd_busy = True
        try:
            return await self._handle_update_apply(u, now, force)
        finally:
            self._upd_busy = False

    async def _handle_update_apply(self, u, now: bool, force: bool) -> dict:
        await u.check()
        if getattr(u, "ui_only", False) and not force:                    # 화면만 바뀜: 다시 켜지 않고 화면 파일만 바꿔 끼움 (매매는 그대로)
            from core import ui_patch
            from ui import server as _srv
            try:
                ver = str(u.latest["version"])
                d = ui_patch.apply(await u.download_ui(), ver, u.code_hash)
                _srv.set_static_dir(d)
                u.refresh_ui()
            except Exception as e:  # noqa: BLE001
                return {**u.status(), "ok": False, "msg": f"화면 업데이트 실패 (그대로 씁니다): {e}"}
            logging.getLogger("main").info("화면만 업데이트했습니다 (v%s, 매매는 멈추지 않음)", ver)
            return {**u.status(), "ok": True, "reload": True,
                    "msg": f"화면만 바뀐 업데이트라 다시 켜지 않고 적용했습니다 (v{ver}). 화면을 새로 불러옵니다."}
        held = self._held_in_market()
        if held and not now:
            await u.check()
            if u.available and u.installable:
                self._upd_pending = True
                return {**u.status(), "ok": True, "pending": True,
                        "msg": f"장중 실제 보유 {held}종목이 있어 바로 설치하면 1~2분 동안 손절 감시가 멈춥니다. "
                               "보유가 정리되거나 장이 끝나면 자동으로 설치합니다."}
        self._upd_pending = False
        await u.check()                      # 누르는 순간 다시 확인 (예전 확인 결과로 판단하지 않게)
        if force and u.latest and u.installable:
            pass                              # 설치가 깨졌을 때: 같은 버전이라도 다시 설치
        elif not u.available:
            latest = (u.latest or {}).get("version", "?")
            return {**u.status(), "ok": False,
                    "msg": f"이미 최신 버전입니다 (지금 v{u.current}, 배포된 최신 v{latest})" if not u.error else u.error}
        if not u.installable:
            return {**u.status(), "ok": False, "msg": "설치형(Windows)에서만 자동 업데이트할 수 있습니다"}
        # 보유 중이어도 업데이트 가능: 포지션·기록은 저장했다가 다시 켜질 때 그대로 이어 받는다.
        # 실행 중이던 시장은 다시 켜진 뒤에도 실행 상태로 이어간다
        for m, e in self.engines.items():
            e.db.kv_set(f"resume_running:{m}", resume_mark(not e.risk.manual_pause), shared=True)
            e._persist_state()
        self._upd_installing = True
        try:
            setup = await u.download()
            try:                                      # 12-25: 설치 직전의 매매 기록·설정을 따로 남겨 둔다 (작아서 금방 끝남, 실패해도 설치는 계속)
                from core import backup
                await asyncio.wait_for(asyncio.to_thread(backup.run, DATA_DIR, u.build), 20)
            except Exception:  # noqa: BLE001
                logging.getLogger("main").warning("업데이트 전 백업 실패 (설치는 계속)", exc_info=True)
            u.launch(setup)
        except Exception as e:  # noqa: BLE001
            self._upd_installing = False
            u.state, u.error = "error", str(e)
            return {**u.status(), "ok": False, "msg": str(e)}
        logging.getLogger("main").warning("업데이트 설치를 위해 종료합니다 (%s → %s)", u.current, u.latest.get("version"))
        asyncio.get_running_loop().call_later(float(getattr(self, "_upd_close_delay", 1.0)), self._close_for_update)
        held = sum(len(e.pf.positions) for e in self.engines.values())
        note = (f" 보유 {held}종목은 다시 켜지면 그대로 이어서 관리합니다 (1~2분 동안은 손절 감시가 멈춥니다"
                + (", 서버 비상 손절 주문은 유지" if self.settings.mode == "live" else "") + ")") if held else ""
        return {**u.status(), "ok": True, "msg": "업데이트를 설치합니다. 잠시 뒤 프로그램이 다시 켜집니다." + note}

    # ------------------------------------------------------------------ 닫기 확인
    def _busy_for_close(self) -> bool:
        # 페이퍼는 항상 돌고 가상 보유는 다시 켜면 이어지므로 닫기 확인에서 뺀다 (실거래만)
        engines = (getattr(self, "engines", {}) or {}).values()
        return any(e.pf.positions or not e.risk.manual_pause for e in engines)

    def _tray_ok(self) -> bool:
        try:
            from core.tray import Tray
            return Tray.available() and getattr(self, "_win", None) is not None
        except Exception:  # noqa: BLE001
            return False

    def _on_closing(self):
        """창 닫기(✕, Alt+F4, 작업 표시줄) → 트레이(숨겨진 아이콘)로 숨긴다 (12-23: 닫으면 페이퍼까지 꺼지던 것).
        완전히 끄기는 트레이 아이콘 메뉴의 '종료'. 트레이를 못 쓰는 실행이면 예전처럼 (매매 중이면 확인창)."""
        if getattr(self, "_allow_close", False):
            return True
        if self._tray_ok():
            threading.Thread(target=self.to_tray, daemon=True).start()
            return False
        if not self._busy_for_close():
            return True
        win = getattr(self, "_win", None)
        if win is not None:
            threading.Thread(target=lambda: win.evaluate_js("window.__askClose && window.__askClose()"),
                             daemon=True).start()
        return False

    def _confirmed_close(self, flatten: bool) -> None:
        async def go():
            if flatten:
                for e in self.engines.values():
                    await e.command("halt")
                    await e.command("close_all")
                for _ in range(80):                 # 최대 20초 동안 체결을 기다림
                    if not any(e.pf.positions for e in self.engines.values()):
                        break
                    await asyncio.sleep(0.25)
            self._allow_close = True
            win = getattr(self, "_win", None)
            if win is not None:
                win.destroy()
            else:
                self._stop_evt.set()
        self._close_fut = asyncio.run_coroutine_threadsafe(go(), self.loop)   # 끝날 때까지 붙잡아 둔다 (core/tasks.py 설명)

    def window_control(self, action: str) -> dict:
        if action in ("close_flatten", "close_keep"):
            self._confirmed_close(action == "close_flatten")
            return {"ok": True}
        api = getattr(self, "_winapi", None)
        if api is None or api._win is None:
            return {"windowed": False}
        if action == "tray":
            return {"windowed": True, "max": api.is_max, **self.to_tray()}
        try:
            if action == "minimize":
                api.minimize()
            elif action == "toggle":
                api.toggle_maximize()
            elif action == "close":
                if not getattr(self, "_allow_close", False) and self._tray_ok():
                    return {"windowed": True, "max": api.is_max, "tray": True, **self.to_tray()}
                if not getattr(self, "_allow_close", False) and self._busy_for_close():
                    return {"windowed": True, "max": api.is_max, "ask": True}   # 매매 중이면 화면의 닫기 확인창으로
                api.close()
            elif action == "drag":
                api.drag()
        except Exception as e:  # noqa: BLE001
            return {"windowed": True, "max": api.is_max, "error": repr(e)}
        if action == "toggle":
            return {"windowed": True, "max": api._max}           # 방금 바꾼 상태 (Windows 가 바꾸기 전에 읽힐 수 있어서)
        return {"windowed": True, "max": api.is_max}

    # ------------------------------------------------------------------ 트레이 (알림 영역)
    def _tray_status(self) -> str:
        eng = getattr(self, "engines", {}) or {}
        if not eng:
            return "시작 중"
        mode = MODE_KO.get(self.settings.mode, self.settings.mode)
        run = any(not e.risk.manual_pause for e in eng.values())
        n = sum(len(e.pf.positions) for e in eng.values())
        return f"{mode} {'자동 매매 중' if run else '정지됨'} · 보유 {n}종목"

    def to_tray(self) -> dict:
        """창을 숨기고 트레이 아이콘만 남긴다 (매매는 계속). 숨기기·열기가 겹치지 않게 한 번에 하나씩."""
        with self.__dict__.setdefault("_tray_lock", threading.RLock()):
            return self._to_tray()

    def _to_tray(self) -> dict:
        from core.tray import Tray
        win = getattr(self, "_win", None)
        if win is None:
            return {"ok": False, "msg": "전용 창에서만 쓸 수 있습니다"}
        if not Tray.available():
            return {"ok": False, "msg": "트레이 기능을 쓸 수 없는 실행입니다 (설치판에서 동작)"}
        tr = self.__dict__.get("_tray")
        if tr is None:
            from ui.server import static_dir
            tr = self._tray = Tray(getattr(self, "_win_title", "") or "단타봇", static_dir() / "icon.png", self.from_tray, self._tray_quit,
                                   status=self._tray_status)
        if getattr(self, "_in_tray", False):             # 이미 숨겨져 있음 (닫기를 여러 번 눌러도 한 번만)
            return {"ok": True, "msg": "이미 트레이에 있습니다"}
        if not tr.show():
            return {"ok": False, "msg": tr.error}
        try:
            api = getattr(self, "_winapi", None)
            if api is not None:
                api.hide()
            else:
                win.hide()
        except Exception as e:  # noqa: BLE001
            tr.hide()
            return {"ok": False, "msg": f"창을 숨기지 못했습니다 ({type(e).__name__})"}
        self._in_tray = True
        logging.getLogger("main").info("창을 트레이로 숨겼습니다 (매매는 계속)")
        if not self.__dict__.get("_tray_told"):            # 처음 숨길 때 한 번: 꺼진 줄 알지 않게
            self._tray_told = True
            tr.notify("숨겨진 아이콘에서 계속 실행 중입니다. 다시 열려면 아이콘을 누르거나 단타봇을 한 번 더 실행, "
                      "완전히 끄려면 아이콘 오른쪽 클릭 > 종료")
        return {"ok": True, "msg": "트레이로 숨겼습니다. 숨겨진 아이콘의 단타봇을 누르거나 단타봇을 한 번 더 실행하면 다시 열립니다"}

    def from_tray(self) -> None:
        with self.__dict__.setdefault("_tray_lock", threading.RLock()):
            self._from_tray()

    def _from_tray(self) -> None:
        win = getattr(self, "_win", None)
        self._in_tray = False
        if win is not None:
            try:
                api = getattr(self, "_winapi", None)
                if api is not None:
                    api.show()                           # 숨기기 전 크기 그대로 (예전엔 restore 로 최대화가 풀렸다)
                else:
                    win.show()
            except Exception:  # noqa: BLE001
                pass
            def _nudge():                                # 화면에 '다시 보임'을 알려 창 상태·아이콘을 새로 읽고 입력을 받게
                try:
                    win.evaluate_js("window.focus(); window.__winShown && window.__winShown()")
                except Exception:  # noqa: BLE001
                    pass
            threading.Timer(0.3, _nudge).start()         # 트레이 쪽 스레드를 붙잡지 않게 따로
        tr = self.__dict__.get("_tray")
        if tr is not None:
            tr.hide()

    def _closing_now(self) -> bool:
        """업데이트·종료로 꺼지는 중인가 (이때는 '창을 보여 달라'는 요청을 받지 않는다: 두 번째 실행이 대신 켜지게)."""
        try:
            return bool(getattr(self, "_allow_close", False)) or self._stop_evt.is_set()
        except Exception:  # noqa: BLE001
            return False

    def _show_requested(self) -> None:
        """이미 켜져 있는데 한 번 더 실행됐을 때: 트레이에 있으면 꺼내고, 내려가 있거나 다른 창 뒤에 있으면 앞으로."""
        lg = logging.getLogger("main")
        if getattr(self, "_in_tray", False):
            self.from_tray()
            lg.info("한 번 더 실행되어 트레이에서 창을 다시 열었습니다")
            return
        api = self.__dict__.get("_winapi") or self.__dict__.get("_api")
        try:
            if api is not None:
                api.front()
            elif getattr(self, "_win", None) is not None:
                self._win.restore()
            lg.info("한 번 더 실행되어 창을 앞으로 가져왔습니다")
        except Exception:  # noqa: BLE001
            first_warn(lg, "창을 앞으로 가져오지 못함")

    def _tray_quit(self) -> None:
        """트레이 '종료': 창을 보이고 평소 닫기처럼 (매매 중이면 확인창)."""
        self.from_tray()
        win = getattr(self, "_win", None)
        if win is None:
            self.request_stop()
            return
        if not getattr(self, "_allow_close", False) and self._busy_for_close():
            win.evaluate_js("window.__askClose && window.__askClose()")
        else:
            self._allow_close = True                 # 트레이 '종료'는 정말 끈다 (닫기 이벤트가 다시 트레이로 보내지 않게)
            self._tray_stop()
            win.destroy()

    def _tray_stop(self) -> None:
        tr = self.__dict__.get("_tray")
        if tr is not None:
            try:
                tr.stop()
            except Exception:  # noqa: BLE001
                pass

    TRAY_FLAG_S = 900                 # 트레이 표시는 15분 안에 다시 켜졌을 때만 (오래된 표시는 무시)

    def _flag_write(self, name: str) -> None:
        """다시 켜진 뒤에 읽을 작은 표시 (update 폴더)."""
        try:
            p = self._upd_file(name)
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(str(time.time()), encoding="utf-8")
        except OSError:
            pass

    def _flag_take(self, name: str, max_age: float) -> bool:
        """표시가 있고 max_age 초 안에 남긴 것이면 True. 표시는 한 번 읽고 지운다."""
        p = self._upd_file(name)
        try:
            at = float(p.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return False
        try:
            p.unlink()
        except OSError:
            pass
        return 0 <= time.time() - at <= max_age

    def _tray_flag_write(self) -> None:
        if getattr(self, "_in_tray", False):
            self._flag_write("tray.flag")

    def _tray_flag_take(self) -> bool:
        """트레이에 숨긴 채 업데이트로 꺼졌었나."""
        return self._flag_take("tray.flag", self.TRAY_FLAG_S)

    def _restore_tray(self) -> None:
        """트레이에 숨겨 둔 채 업데이트했으면 다시 켜진 뒤에도 트레이로 (창이 앞으로 나와 하던 작업을 가리지 않게).
        Windows 자동 실행(--tray)으로 켜졌을 때도 트레이에서 시작한다.
        창이 열려 있던 채 자동 업데이트됐으면 작업 표시줄로 내려 둔다 (자리를 비운 사이 다른 창 앞으로 나오지 않게)."""
        flagged = self._tray_flag_take()
        to_min = self._flag_take("min.flag", self.TRAY_FLAG_S)
        if (flagged or getattr(getattr(self, "args", None), "tray", False)) and self._tray_ok():
            self._tray_told = True                        # '숨겨진 아이콘에서 실행 중' 안내 풍선은 다시 띄우지 않음
            threading.Timer(1.5, self.to_tray).start()
        elif to_min:
            threading.Timer(1.5, self._minimize_quiet).start()

    def _minimize_quiet(self) -> None:
        api = getattr(self, "_winapi", None)
        try:
            if api is not None:
                api.minimize()
            elif getattr(self, "_win", None) is not None:
                self._win.minimize()
        except Exception:  # noqa: BLE001
            first_warn(logging.getLogger("main"), "창 최소화 실패")

    def _close_for_update(self) -> None:
        self._tray_flag_write()
        self._allow_close = True
        self._tray_stop()
        self._stop_evt.set()
        win = getattr(self, "_win", None)
        if win is not None:
            try:
                win.destroy()
            except Exception:  # noqa: BLE001
                pass

    async def handle_intel(self, body: dict) -> dict:
        """설정 > AI·재료: status / save (키는 금고에, 켜기·예산·SEC 이메일은 설정 파일에) / test."""
        from notify.telegram_setup import mask
        act = str(body.get("action", "status"))
        sec, it = self.settings.secrets, self.settings.intel
        engines = getattr(self, "engines", {}) or {}
        if act == "status":
            per = {m: e.intel.status() for m, e in engines.items() if getattr(e, "intel", None) is not None}
            usage = next(iter(per.values()))["usage"] if per else {"calls": 0, "usd": 0.0}
            return {"ok": True, "keys": {"anthropic": mask(sec.anthropic_api_key), "dart": mask(sec.dart_api_key),
                                         "naver_id": mask(sec.naver_client_id), "naver_secret": mask(sec.naver_client_secret)},
                    "materials": it.materials, "candidates": it.candidates, "budget": it.budget_usd, "sec_email": it.sec_email,
                    "usage": usage, "markets": per, "mode": self.settings.mode,
                    "pw": bool(getattr(getattr(self, "_gate", None), "needs_password", False))}
        if act == "test":
            out = {}
            for m, e in engines.items():
                mt = getattr(e, "intel", None)
                if mt is not None and mt.claude.ready:
                    out["claude"] = await mt.claude.test()
                    break
            for m, e in engines.items():
                mt = getattr(e, "intel", None)
                if mt is not None and mt.on:
                    try:
                        await mt.tick()
                        out[m] = {"ok": not mt.status()["errors"], "msg": "; ".join(mt.status()["errors"]) or "자료 받기 정상"}
                    except Exception as ex:  # noqa: BLE001
                        out[m] = {"ok": False, "msg": repr(ex)[:120]}
            return {"ok": all(v.get("ok") for v in out.values()) if out else False, "results": out,
                    "msg": " · ".join(f"{k}: {v['msg']}" for k, v in out.items()) or "저장된 키가 없습니다"}
        if act != "save":
            return {"ok": False, "msg": "지원하지 않는 요청"}
        # 켜기·예산·이메일 (비밀이 아니므로 설정 파일)
        env = {"AI_MATERIALS": "true" if body.get("materials", it.materials) else "false",
               "AI_CANDIDATES": "true" if body.get("candidates", it.candidates) else "false"}
        try:
            raw = str(body.get("budget", it.budget_usd) or "").strip()
            env["AI_BUDGET_USD"] = str(max(0.0, min(100.0, float(raw)))) if raw else "0"     # 비우거나 0 = 제한 없음
            env["AI_BUDGET_SET"] = "1"
        except (TypeError, ValueError):
            return {"ok": False, "msg": "하루 사용 한도는 숫자(달러)로 넣거나 비워 두세요 (비우면 제한 없음)"}
        email = str(body.get("sec_email", it.sec_email) or "").strip()
        if email and not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email):
            return {"ok": False, "msg": "SEC 연락처는 이메일 형식이어야 합니다"}
        env["SEC_EMAIL"] = email
        for k, v in env.items():
            set_env_value(ENV_PATH, k, v)
        for st in [self.settings, *self.settings_by_market.values()]:
            st.intel.materials, st.intel.candidates = env["AI_MATERIALS"] == "true", env["AI_CANDIDATES"] == "true"
            st.intel.budget_usd, st.intel.sec_email = float(env["AI_BUDGET_USD"]), email
        # 키 (입력한 것만 바꾼다, 시작 암호 필요)
        keys = {k: str(body.get(k) or "").strip() for k in INTEL_KEYS}
        keys = {k: v for k, v in keys.items() if v}
        if keys:
            if any(len(v) < 8 or len(v) > 300 or re.search(r"\s", v) for v in keys.values()):
                return {"ok": False, "msg": "키 형식이 이상합니다 (공백 없이 그대로 붙여 넣으세요)"}
            gate = getattr(self, "_gate", None)
            if gate is None:
                return {"ok": False, "msg": "키 보관함이 없어 저장할 수 없습니다"}
            # 12-09: 예전 금고는 AI 키를 저장 목록에 없다고 버려서, 다시 켜면 Claude 키가 사라졌다
            r = await gate.save_keys(keys, str(body.get("password") or ""))
            if not r["ok"]:
                return r
            REDACT.add(list(keys.values()))
            self._secrets.update(keys)
            for st in [self.settings, *self.settings_by_market.values()]:
                for k, v in keys.items():
                    setattr(st.secrets, k, v)
        for e in engines.values():
            mt = getattr(e, "intel", None)
            if mt is None:
                continue
            sc = e.s.secrets
            mt.claude.key, mt.claude.daily_usd = sc.anthropic_api_key, e.s.intel.budget_usd
            if mt.dart is not None:
                mt.dart.key = sc.dart_api_key
            if mt.news is not None:
                mt.news.cid, mt.news.secret, mt.news.mode = sc.naver_client_id, sc.naver_client_secret, ""
            if mt.edgar is not None:
                mt.edgar.email = e.s.intel.sec_email
        return {"ok": True, "msg": "저장했습니다" + (" (키는 금고에 암호화)" if keys else "")}

    async def handle_allowed_ip(self, body: dict) -> dict:
        """설정 > 토스 허용 IP. status: 저장된 값 · 이 PC 공인 IP / save: 저장하고 바로 다시 비교.
        토스에 실제로 등록하는 곳은 토스증권 WTS > 설정 > Open API 이고, 여기 값은 봇이 '같은 네트워크인지' 비교할 때만 쓴다."""
        import ipaddress
        act = str(body.get("action", "status"))
        now = await public_ip()
        cur = str(self._secrets.get("allowed_ip", "") or "")
        if act == "status":
            return {"ok": True, "ip": cur, "now": now, "match": (not cur) or (now is None) or now == cur}
        if act != "save":
            return {"ok": False, "msg": "지원하지 않는 요청"}
        ip = str(body.get("ip") or "").strip()
        if ip:
            try:
                ip = str(ipaddress.ip_address(ip))
            except ValueError:
                return {"ok": False, "msg": "IP 주소 형식이 아닙니다 (예: 123.45.67.89)"}
        gate = getattr(self, "_gate", None)
        if gate is None:
            return {"ok": False, "msg": "키 보관함이 없어 저장할 수 없습니다"}
        r = await gate.save_keys({"allowed_ip": ip} if ip else {}, "", clear=() if ip else ("allowed_ip",))
        if not r["ok"]:
            return {"ok": False, "msg": f"저장 실패: {r['msg']}"}
        self._secrets["allowed_ip"] = ip
        for s in [self.settings, *self.settings_by_market.values()]:
            if hasattr(s.secrets, "allowed_ip"):
                s.secrets.allowed_ip = ip
        sh = getattr(self, "_shared", None)
        if hasattr(sh, "retry_auth"):
            sh.retry_auth()                          # 토스에서도 방금 바꿨을 수 있으니 바로 다시 접속해 본다
        match = (not ip) or (now is None) or now == ip or toss_accepts(sh)
        note = "" if match else ("지금 공인 IP가 저장한 허용 IP와 다릅니다. 토스 WTS > 설정 > Open API > 허용 IP 를 바꾸거나 "
                                 "등록한 네트워크에서 실행하세요. 신규 진입을 멈췄습니다.")
        for e in (getattr(self, "engines", {}) or {}).values():
            if match and e.risk.auto_hold == "허용 IP 불일치":
                e.risk.auto_hold = ""
                e.status_msg = ""
                e.log("info", "허용 IP 확인: 지금 PC 와 같습니다. 신규 진입을 다시 허용합니다", "engine")
            elif not match:
                e.risk.auto_hold = "허용 IP 불일치"
                e.status_msg = note
        logging.getLogger("main").info("허용 IP 를 바꿨습니다 (%s)", "지금 PC 와 같음" if match else "지금 PC 와 다름")
        return {"ok": True, "ip": ip, "now": now, "match": match,
                "msg": ("저장했습니다. 지금 PC 와 같아 매매를 계속합니다" if match and ip else
                        "저장했습니다. 허용 IP 비교를 끕니다" if not ip else "저장했습니다. " + note)}

    async def handle_telegram(self, body: dict) -> dict:
        """설정 > 텔레그램: status / find (chat id 찾기) / save (금고에 저장 + 시험 발송) / test."""
        from notify import telegram_setup as ts
        from notify.mute import view as mute_view
        act = str(body.get("action", "status"))
        sec = self.settings.secrets
        if act == "status":
            return {"ok": True, "enabled": bool(sec.telegram_bot_token and sec.telegram_chat_id),
                    "token": ts.mask(sec.telegram_bot_token), "chat": ts.mask(sec.telegram_chat_id),
                    "daily": bool(self.settings.notify.daily_report), "mode": self.settings.mode,
                    "detail": bool(self.settings.notify.detail), "kinds": mute_view(),
                    "pw": bool(getattr(getattr(self, "_gate", None), "needs_password", False))}
        if act == "find":
            token = str(body.get("token") or "").strip() or sec.telegram_bot_token
            return await ts.find_chats(token)
        if act == "test":
            if not (sec.telegram_bot_token and sec.telegram_chat_id):
                return {"ok": False, "msg": "먼저 토큰과 chat id 를 저장하세요"}
            return await ts.send_test(sec.telegram_bot_token, sec.telegram_chat_id, "[단타봇] 시험 메시지: 연결이 정상입니다")
        if act == "mute":                            # 알림 종류별 받기/안 받기 (텔레그램 버튼과 같은 설정)
            from notify.mute import set_muted, view
            if not set_muted(str(body.get("kind") or ""), not bool(body.get("on"))):
                return {"ok": False, "msg": "이 알림은 끌 수 없습니다"}
            return {"ok": True, "kinds": view()}
        if act == "detail":                          # 자세한 알림 켜기/끄기 (설정 파일에 저장, 바로 적용)
            on = bool(body.get("on"))
            try:
                set_env_value(ENV_PATH, "NOTIFY_DETAIL", "1" if on else "0")
            except OSError as e:
                return {"ok": False, "msg": f"저장 실패: {e}"}
            for st in [self.settings, *self.settings_by_market.values()]:
                st.notify.detail = st.notify.missed_alerts = on
            for e in getattr(self, "engines", {}).values():
                e.notifier.detail = on
                e.s.notify.detail = e.s.notify.missed_alerts = on
            if self._sum_notifier is not None:
                self._sum_notifier.detail = on
            return {"ok": True}
        if act != "save":
            return {"ok": False, "msg": "지원하지 않는 요청"}
        token = str(body.get("token") or "").strip() or sec.telegram_bot_token
        chat = str(body.get("chat_id") or "").strip() or sec.telegram_chat_id
        pw = str(body.get("password") or "")
        if not ts.valid_token(token):
            return {"ok": False, "msg": "봇 토큰 형식이 아닙니다 (예: 123456789:ABC...)"}
        if not re.fullmatch(r"-?\d{3,20}", chat or ""):
            return {"ok": False, "msg": "chat id 는 숫자입니다. 'chat id 찾기'를 눌러 채우세요"}
        gate = getattr(self, "_gate", None)
        if gate is None:
            return {"ok": False, "msg": "키 보관함이 없어 저장할 수 없습니다"}
        if gate.needs_password:                               # Windows 암호화를 못 쓰는 PC 만: 먼저 암호 확인
            from core.vault import VaultError
            try:
                await asyncio.get_running_loop().run_in_executor(None, gate.vault.unlock, pw)
            except VaultError as e:
                return {"ok": False, "msg": f"시작 암호 확인 실패: {e}"}
        sent = await ts.send_test(token, chat, "[단타봇] 텔레그램 알림을 연결했습니다. 하루 요약·실거래 전환·이상 경고가 이 대화방으로 옵니다")
        if not sent["ok"]:
            return sent
        r = await gate.save_keys({"telegram_bot_token": token, "telegram_chat_id": chat}, pw)
        if not r["ok"]:
            return {"ok": False, "msg": f"저장 실패: {r['msg']}"}
        self._secrets.update(telegram_bot_token=token, telegram_chat_id=chat)
        for s in self.settings_by_market.values():
            s.secrets.telegram_bot_token, s.secrets.telegram_chat_id = token, chat
            s.notify.telegram_enabled = True
        self.settings.notify.telegram_enabled = True
        for e in getattr(self, "engines", {}).values():
            n = e.notifier
            n.token, n.chat_id, n.enabled = token, chat, True
        if self._sum_notifier is not None:
            await self._sum_notifier.close()
            self._sum_notifier = None
        if self._tg is not None:                     # 원격 명령(/status 등)도 새 토큰으로
            await self._tg.stop()
            from notify.telegram_control import TelegramControl
            self._tg = self._tg_wire(TelegramControl(token, chat, self.engines))
            if self.settings.mode in ("paper", "live"):
                self._tg.start()
        logging.getLogger("main").info("텔레그램 알림을 연결했습니다 (chat %s)", ts.mask(chat))
        return {"ok": True, "msg": "저장했습니다. 텔레그램에 연결 메시지를 보냈습니다"}

    async def set_market_mode(self, market: str, paper: bool) -> dict:
        """설정 > 미국은 페이퍼로. 바꾸면 엔진을 같은 모드로 다시 띄운다 (보유 종목은 기록 그대로 이어 받음)."""
        if market != "US":
            return {"ok": False, "msg": "지금은 미국만 따로 정할 수 있습니다"}
        paper = bool(paper)
        if paper == self.us_paper:
            return {"ok": True, "msg": "이미 그렇게 되어 있습니다", "us_paper": paper}
        us = (getattr(self, "engines", {}) or {}).get("US")
        if us is not None and us.mode == "live" and us.pf.positions:
            return {"ok": False, "msg": f"미국 실제 보유 종목 {len(us.pf.positions)}개가 있습니다. 포지션 종료 후 바꾸세요"}
        if us is not None and us.mode != "live" and us.pf.positions:   # 페이퍼(가상) 보유는 가상으로 정리하고 바꾼다
            await us.command("close_all")
            for _ in range(40):
                if not us.pf.positions:
                    break
                await asyncio.sleep(0.25)
        set_env_value(ENV_PATH, "US_PAPER_ONLY", "true" if paper else "false")
        self.us_paper = paper
        logging.getLogger("main").warning("미국 모드: %s", "페이퍼 (실거래 중에도)" if paper else "전체 모드를 따름")
        if self.settings.mode == "live":                 # 실거래 중이면 엔진을 다시 띄워 바로 반영
            for e in self.engines.values():
                e.db.kv_set(f"resume_running:{e.market}", resume_mark(not e.risk.manual_pause), shared=True)
            self._switch_to = self.settings.mode
            self._switch_evt.set()
        live = self.settings.mode == "live"
        msg = "미국은 페이퍼로 매매합니다" if paper else ("미국도 실거래로 매매합니다" if live else "미국은 전체 모드를 따릅니다 (지금은 페이퍼)")
        return {"ok": True, "msg": msg, "us_paper": paper}

    # ------------------------------------------------------------------ 실거래 잠금 (설정 화면에서만 켜고 끈다)
    def _live_engines(self) -> list:
        pens = getattr(getattr(self, "penny", None), "engines", None) or {}
        return [e for e in [*(getattr(self, "engines", {}) or {}).values(), *pens.values()] if e.mode == "live"]

    async def handle_live_lock(self, body: dict) -> dict:
        """status: 지금 상태 / {"on": true}: 잠그기 (바로) / {"on": false, "confirm": "해제"}: 풀기."""
        lk = live_lock()
        if "on" not in body:
            return {"ok": True, **lk.view(), "confirm": LOCK_CONFIRM}
        lg = logging.getLogger("main")
        if body["on"] is True:
            was, saved = lk.on, lk.lock()
            n = 0
            for e in self._live_engines():               # 이미 나가 있는 매수 주문은 취소
                try:
                    n += sum(1 for o in e.om.active_orders() if o.purpose == Purpose.ENTRY)
                    await e.om.cancel_all(Purpose.ENTRY, "실거래 잠금")
                except Exception:  # noqa: BLE001
                    lg.warning("실거래 잠금: 미체결 매수 취소 실패", exc_info=True)
            if not was:
                lg.warning("실거래 잠금을 켰습니다 (미체결 매수 %d건 취소 요청)", n)
                spawn(self._tg_send("ARM", ["[단타봇] 실거래 잠금을 켰습니다\n실제 매수는 나가지 않고 가상 매매만 계속합니다"]))
            msg = "잠갔습니다. 실제 매수는 나가지 않고, 가상 매매와 실제 보유 관리는 계속합니다"
            if n:
                msg += f" (미체결 매수 {n}건 취소 요청)"
            if not saved:
                msg += ". 다만 파일에 저장하지 못해 다시 켜면 풀릴 수 있습니다. 다시 켠 뒤 확인해 주세요"
            return {"ok": True, **lk.view(), "msg": msg}
        if body["on"] is not False:
            return {"ok": False, **lk.view(), "msg": "켜기 또는 끄기만 고를 수 있습니다"}
        if str(body.get("confirm") or "").strip() != LOCK_CONFIRM:
            return {"ok": False, **lk.view(), "msg": f"풀려면 '{LOCK_CONFIRM}' 라고 적어 주세요"}
        if not lk.on:
            return {"ok": True, **lk.view(), "msg": "이미 풀려 있습니다"}
        for e in (getattr(self, "engines", {}) or {}).values():      # 푸는 순간 바로 사지 않게 단타는 꺼 둔 채로 시작
            if e.mode == "live" and not e.risk.manual_pause:
                await e.command("halt")
        if not lk.unlock():
            return {"ok": False, **lk.view(), "msg": "저장하지 못해 풀지 않았습니다. 잠금은 그대로입니다"}
        lg.warning("사용자가 설정 화면에서 실거래 잠금을 풀었습니다")
        spawn(self._tg_send("ARM", ["[단타봇] 실거래 잠금을 풀었습니다\n이제 실제 매수가 나갈 수 있습니다"]))
        return {"ok": True, **lk.view(), "msg": "잠금을 풀었습니다. 단타는 '자동매매'를 눌러야 시작합니다. 동전주와 코인 현물은 검증을 통과하면 바로 실거래로 올라갑니다"}

    # ------------------------------------------------------------------ 실거래 옆 페이퍼 (시장별, 다시 시작 없이)
    async def _start_paper(self, m: str) -> Engine:
        live = self.engines[m]
        s = load_settings("paper", market=m)
        s.ui_port = self.settings.ui_port
        s.secrets = live.s.secrets
        e = Engine(s, md=self._shared, shadow=True)
        e.peer = live
        e.others_busy = live.others_busy
        # 페이퍼 엔진의 토스 조회는 실거래보다 뒤에 선다 (엔진이 만드는 작업 모두 이 우선순위를 물려받음)
        ctx = contextvars.copy_context()
        ctx.run(REQ_PRIO.set, 4)
        await asyncio.get_running_loop().create_task(e.start(), context=ctx)
        self.paper_engines[m] = e
        self._link_fills(m)                                  # 실거래·페이퍼 체결 실시간 비교
        self.ui.paper = self.paper_engines
        logging.getLogger("main").warning("%s 페이퍼를 켰습니다 (실거래와 따로, 자동 매매 %s)", m,
                                          "켜짐" if not e.risk.manual_pause else "꺼짐")
        return e

    FILL_GAP_S, FILL_GAP_BPS, FILL_GAP_TICKS = 300, 30.0, 2

    def _link_fills(self, m: str) -> None:
        """실거래와 지금 전략 페이퍼의 같은 종목·같은 방향 체결을 5분 안에서 짝지어, 실거래가 0.3% 이상 · 2틱 이상
        불리하면 장중에 바로 알린다 (예전엔 장 마감 뒤에만 비교)."""
        live, pa = self.engines.get(m), self.paper_engines.get(m)
        if live is None or pa is None or live.mode != "live":
            return
        live.om.on_fill = lambda s, p, px, q: self._fill_pair(m, "live", s, p, px)
        pa.om.on_fill = lambda s, p, px, q: self._fill_pair(m, "paper", s, p, px)

    def _fill_pair(self, m: str, side: str, sym: str, purpose: str, px: float) -> None:
        import time as _t
        from core.ticks import tick_size
        book = self.__dict__.setdefault("_fill_book", {})
        now = _t.monotonic()
        key = (m, sym, purpose)
        rec = book.setdefault(key, {})
        rec[side] = (now, px)
        for k in [k for k, v in book.items() if all(now - t > self.FILL_GAP_S for t, _ in v.values())]:
            book.pop(k, None)                                  # 오래된 것은 버린다
        if "live" not in rec or "paper" not in rec or rec.get("sent"):
            return
        (tl, pl), (tp, pp) = rec["live"], rec["paper"]
        if abs(tl - tp) > self.FILL_GAP_S or not pp:
            return
        live = self.engines.get(m)
        if live is None:
            return
        worse = (pl - pp) if purpose == "ENTRY" else (pp - pl)        # + 면 실거래가 불리
        tk = tick_size(pp, live.om.sec_type(sym)) or 1
        bps = worse / pp * 1e4
        rec["sent"] = True
        if bps >= self.FILL_GAP_BPS and worse / tk >= self.FILL_GAP_TICKS:
            from core.market import fmt_money as _fm
            nm = live.scanner.name(sym)
            live._alert("FILL_GAP", f"실거래 체결이 페이퍼보다 불리: {nm} {'매수' if purpose == 'ENTRY' else '매도'} "
                                    f"실거래 {_fm(m, pl)} vs 페이퍼 {_fm(m, pp)} ({worse / tk:.0f}틱, {bps / 100:.2f}%). "
                                    "호가가 얇거나 주문이 늦었을 수 있습니다")

    async def _stop_paper(self, m: str) -> None:
        e = self.paper_engines.pop(m, None)
        self.ui.paper = self.paper_engines
        if e is not None:
            await e.stop()

    async def _start_cand(self, m: str) -> Engine | None:
        """후보 전략 페이퍼: 지금 전략 페이퍼와 같은 시세·같은 가상 금액으로, 전략만 자동 판단 표의 2등으로."""
        from backtest.auto_tune import challenger
        from datetime import datetime as _dt, timedelta as _td, timezone as _tz
        ch = challenger(m) or self._last_cand(m)
        if ch is None:
            return None
        live = self.engines[m]
        s = load_settings("paper", market=m, active={"pick": ch["name"], "params": ch["params"], "trade": True})
        s.ui_port = self.settings.ui_port
        s.secrets = live.s.secrets
        s.db_path = str(DATA_DIR / f"daytrade_{m.lower()}_cand.sqlite3")
        e = Engine(s, md=self._shared, shadow=True, variant="cand")
        e.peer = live
        e.others_busy = live.others_busy
        today = _dt.now(_tz(_td(hours=9))).date().isoformat()
        from broker.paper_broker import FILL_MODEL
        if e.db.kv_get("cand_name") != ch["name"] or e.db.kv_get("cand_model") != FILL_MODEL:   # 후보나 체결 방식이 바뀌면 새로 비교
            e.db.kv_set("cand_name", ch["name"])
            e.db.kv_set("cand_model", FILL_MODEL)
            e.db.kv_set("cand_since", today)
        e.cand = {"name": ch["name"], "label": ch["label"], "since": e.db.kv_get("cand_since", today),
                  "replay_score": ch["score"], "replay_days": ch["days"], "active_label": ch["active_label"],
                  "active_score": ch["active_score"], "fresh": ch.get("fresh")}
        e.db.kv_set("cand_info", {k: ch.get(k) for k in ("name", "label", "score", "days", "active_label", "active_score", "fresh")})
        pa = self.paper_engines.get(m)
        if pa is not None and abs(e.s.risk.capital - pa.s.risk.capital) > 1e-6:
            e._set_shadow_capital(pa.s.risk.capital)            # 지금 전략 페이퍼와 같은 금액으로 비교
        ctx = contextvars.copy_context()
        ctx.run(REQ_PRIO.set, 5)
        await asyncio.get_running_loop().create_task(e.start(), context=ctx)
        self.cand_engines[m] = e
        self.ui.cand = self.cand_engines
        if ch["days"]:
            fr = ch.get("fresh") or {}
            ftxt = f" · 처음 보는 {fr['n']}일 {fr['sum'] * 100:+.2f}% vs {fr['base'] * 100:+.2f}%" if fr.get("n") else ""
            logging.getLogger("main").warning("%s 후보 전략 페이퍼를 켰습니다: %s (리플레이 %d일 %+.2f%%, 지금 전략 %s %+.2f%%%s)", m,
                                              ch["label"], ch["days"], ch["score"] * 100, ch["active_label"], ch["active_score"] * 100, ftxt)
        else:
            logging.getLogger("main").warning("%s 후보 전략 페이퍼를 켰습니다: %s (지난번 후보를 이어서, 자동 판단 표 다시 계산 중)",
                                              m, ch["label"])
        return e

    def _last_cand(self, m: str) -> dict | None:
        """자동 판단 표를 다시 계산하는 중이라 2등을 아직 모를 때: 지난번 후보 전략으로 후보 페이퍼를 이어서 켠다
        (12-09: 업데이트로 다시 켜자 미국 표가 새로 계산 중이라 후보 탭이 사라졌다)."""
        from backtest.walkforward import candidates
        from storage.logger_db import LoggerDB
        path = DATA_DIR / f"daytrade_{m.lower()}_cand.sqlite3"
        if not path.exists():
            return None
        db = LoggerDB(str(path), "paper")
        try:
            info = db.kv_get("cand_info") or {"name": db.kv_get("cand_name")}
        finally:
            db.close()
        name = (info or {}).get("name")
        cands = candidates(m)
        if not name or name not in cands:
            return None
        from backtest.auto_tune import label
        return {"name": name, "label": info.get("label") or label(name), "params": cands[name], "score": info.get("score") or 0.0,
                "days": info.get("days") or 0, "active_label": info.get("active_label") or "", "active_score": info.get("active_score") or 0.0}

    async def _stop_cand(self, m: str) -> None:
        e = self.cand_engines.pop(m, None)
        self.ui.cand = self.cand_engines
        if e is not None:
            await e.stop()

    async def _ensure_paper(self) -> None:
        if self._shared is None:
            return
        from backtest.auto_tune import challenger
        # 동전주 탭은 페이퍼·후보와 같이 켠다 (예전엔 둘이 다 켜진 뒤라 화면에 탭이 늦게 나왔다)
        penny_task = asyncio.ensure_future(self.penny.ensure())
        async with self._paper_lock:
            for m, e in list(self.engines.items()):
                if e.mode == "live" and m not in self.paper_engines:
                    try:
                        await self._start_paper(m)
                    except Exception:  # noqa: BLE001
                        logging.getLogger("main").warning("%s 페이퍼를 켜지 못했습니다 (5분 뒤 다시)", m, exc_info=True)
            for m, e in list(self.engines.items()):
                if e.mode != "live" or m not in self.paper_engines:
                    continue
                c = self.cand_engines.get(m)
                try:
                    if c is not None:
                        pa = self.paper_engines[m]
                        flat = not c.pf.positions and not c._is_market_hours()
                        ch = challenger(m)
                        if flat and ch is not None and ch["name"] != (c.cand or {}).get("name"):
                            logging.getLogger("main").info("%s 후보 전략이 바뀌어 다시 켭니다: %s → %s", m,
                                                           (c.cand or {}).get("label"), ch["label"])
                            await self._stop_cand(m)
                            c = None
                        elif not c.pf.positions and abs(c.s.risk.capital - pa.s.risk.capital) > 1e-6:
                            c._set_shadow_capital(pa.s.risk.capital)
                    if c is None:
                        await self._start_cand(m)
                except Exception:  # noqa: BLE001
                    logging.getLogger("main").warning("%s 후보 전략 페이퍼를 켜지 못했습니다 (5분 뒤 다시)", m, exc_info=True)
            for m, e in self.engines.items():          # 자동 제외를 풀면 페이퍼들도 바로 따라가게
                e._shadows = [x for x in (self.paper_engines.get(m), self.cand_engines.get(m)) if x is not None]
        try:
            await penny_task
        except Exception:  # noqa: BLE001
            logging.getLogger("main").warning("동전주 탭 점검 실패", exc_info=True)
        for c in self._coins():
            if c.paused:                   # 예전 버전에서 꺼 둔 코인 페이퍼도 다시 켠다
                c.set_paused(False)

    async def _paper_keeper(self) -> None:
        while True:
            await asyncio.sleep(300)
            try:
                await self._ensure_paper()
            except Exception:  # noqa: BLE001
                first_warn(logging.getLogger("main"), "가상 매매 엔진 확인 실패 (5분 뒤 다시)")

    def _coins(self) -> list:
        return [c for c in (getattr(self, "coin", None), getattr(self, "coin_fut", None),
                            getattr(self, "coin_fut_eth", None)) if c is not None]

    async def set_paper(self, market: str, on: bool | None = None) -> dict:
        """페이퍼 상태 (국내·미국·코인). 페이퍼는 항상 켜져 있다: 끄기는 받지 않고, 켜기는 꺼져 있으면 다시 켠다."""
        market = (market or "").upper()
        if market == "COIN":
            coins = self._coins()
            if on is not None:
                for c in coins:
                    c.set_paused(False)
            notional = coins[0].state.get("notional") if coins else None
            return {"ok": on is not False, "on": bool(coins), "always": True, "capital": notional, "currency": "KRW",
                    "msg": "코인 페이퍼는 항상 켜져 있습니다"}
        live = (self.engines or {}).get(market)
        if live is None:
            return {"ok": False, "msg": "엔진을 준비하는 중입니다. 잠시 뒤 다시 눌러 주세요"}
        if live.mode != "live" or self._shared is None:
            return {"ok": True, "on": True, "whole": True, "always": True,
                    "capital": live.s.risk.capital, "currency": live.prof.currency,
                    "msg": "이 시장은 지금 전체가 페이퍼로 돌고 있습니다"}
        if on is True and market not in self.paper_engines:
            await self._ensure_paper()
        e = self.paper_engines.get(market)
        return {"ok": on is not False and e is not None, "on": e is not None, "always": True,
                "capital": e.s.risk.capital if e else None, "currency": live.prof.currency,
                "running": bool(e and not e.risk.manual_pause),
                "msg": "페이퍼는 항상 켜져 있습니다 (알고리즘 개선용 기록)" if e is not None
                else "페이퍼를 켜지 못했습니다. 5분 뒤 다시 켭니다"}

    async def request_mode(self, new: str, password: str = "") -> dict:
        """UI 의 모드 버튼. 페이퍼 → 실거래: 페이퍼(가상) 포지션은 가상으로 정리하고 바로 전환.
        실거래 → 페이퍼: 실제 보유 종목이 있으면 관리가 끊기므로 전환하지 않는다."""
        cur = self.settings.mode
        if new not in ("paper", "live"):
            return {"ok": False, "msg": "페이퍼 또는 실거래만 고를 수 있습니다"}
        if new == cur:
            return {"ok": True, "msg": "이미 그 모드입니다"}
        if not (self._secrets.get("client_id") and self._secrets.get("client_secret")):
            return {"ok": False, "msg": "토스 API 키가 없습니다. 처음 설정에서 키를 넣어야 합니다"}
        held = sum(len(e.pf.positions) for e in self.engines.values())
        if held and cur == "live":
            return {"ok": False, "msg": f"실제 보유 종목 {held}개가 있습니다. 포지션 종료 후 전환하세요"}
        if held:   # 페이퍼 가상 포지션: 가상으로 정리해 기록을 마무리한 뒤 전환
            for e in self.engines.values():
                await e.command("close_all")
            for _ in range(40):
                if not any(e.pf.positions for e in self.engines.values()):
                    break
                await asyncio.sleep(0.25)
        set_env_value(ENV_PATH, "BOT_MODE", new)
        self._switch_to = new
        self._switch_evt.set()
        return {"ok": True, "msg": f"{MODE_KO[new]} 모드로 전환합니다"}

    def _thread(self) -> None:
        asyncio.set_event_loop(self.loop)
        self.loop.set_exception_handler(_loop_errors)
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
        if getattr(sys, "frozen", False):
            # 이미 켜져 있으면: 켜져 있는 쪽 창을 앞으로 가져오고 끝낸다 (12-25, core/show_signal.py). 업데이트 직후엔 이전 창이
            # 완전히 닫힐 때까지 잠깐 기다렸다가 확인. 자동 실행(--tray)으로 겹쳐 켜진 것이면 창을 건드리지 않고 조용히 끝낸다
            from core import show_signal
            if show_signal.second_launch(self.settings.ui_port, bool(getattr(self.args, "tray", False)),
                                         already_running, notify_already_running):
                return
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
            if not webview2_available():
                # WebView2 런타임이 없는 PC (일부 Windows 10): 옛 IE 엔진으로 뜨면 화면이 깨지므로 기본 브라우저로 연다
                logging.getLogger("main").warning("Microsoft Edge WebView2 런타임이 없어 기본 브라우저로 엽니다")
                webbrowser.open(url)
                notify_box("단타봇", "Microsoft Edge WebView2 런타임이 없어 기본 브라우저로 화면을 엽니다.\n\n"
                                    "전용 창으로 쓰려면 Microsoft 사이트에서 'WebView2 런타임'을 설치한 뒤 다시 실행하세요.\n"
                                    "이 창을 닫아도 프로그램은 계속 실행되며, 브라우저 화면의 종료 버튼으로 끝낼 수 있습니다.")
                self._wait()
                return
            title = {"demo": "단타봇 · 데모", "paper": "단타봇 · 페이퍼", "live": "단타봇 · 실거래"}[self.settings.mode]
            try:
                webview.settings["DRAG_REGION_DIRECT_TARGET_ONLY"] = True   # 버튼을 눌러도 창이 끌리지 않게
            except Exception:  # noqa: BLE001
                pass
            # Windows 기본 제목줄(최소화·최대화·닫기, 더블클릭 최대화, 창 크기 조절, 화면 분할)을 그대로 쓰되
            # 검은색으로 칠해서 화면과 한 덩어리로 보이게 한다
            win = webview.create_window(title, url, width=1480, height=920, min_size=(1100, 720),
                                        background_color="#000000", text_select=True, maximized=True)
            api = WindowApi()
            api._win, api._title = win, title
            win.events.maximized += api._on_max
            win.events.restored += api._on_restore

            def _shown():
                dark_titlebar(win, title)
                if strip_caption(win, title):        # 제목줄 없이 화면 위쪽 막대 + 창 버튼으로
                    self._winapi = api
                try:
                    self._restore_tray()
                except Exception:  # noqa: BLE001
                    first_warn(logging.getLogger("main"), "트레이 복원 실패")
            win.events.shown += _shown
            win.events.closing += self._on_closing      # 매매 중이면 바로 닫지 않고 확인창
            win.events.closed += self.request_stop
            self._win = win
            self._win_title = title
            self._api = api
            try:                                         # 한 번 더 실행되면 이 창을 앞으로 (트레이에 있으면 꺼낸다)
                from core import show_signal
                self._show_watch = show_signal.Watcher(self._show_requested, busy=self._closing_now)
                self._show_watch.start()
            except Exception:  # noqa: BLE001
                first_warn(logging.getLogger("main"), "창 다시 띄우기 감시를 시작하지 못함")
            webview.start(private_mode=False)
            sw = self.__dict__.get("_show_watch")
            if sw is not None:
                sw.stop()
            self._tray_stop()
            self.request_stop()
        self.stopped.wait(15)

    def _wait(self) -> None:
        try:
            while not self.stopped.wait(0.5):
                pass
        except KeyboardInterrupt:
            self.request_stop()


def _loop_errors(loop, ctx) -> None:
    """끝난 작업의 예외 처리: 종료·재연결 중 닫히는 연결에 쓰려다 난 오류는 정상 (12-09 업데이트 종료 때 ERROR 로 찍힘)."""
    exc = ctx.get("exception")
    name = type(exc).__name__ if exc else ""
    if name in ("ClientConnectionResetError", "ConnectionResetError", "CancelledError") or "closing transport" in str(exc or ""):
        logging.getLogger("main").debug("연결 종료 중 오류 무시: %r", exc)
        return
    loop.default_exception_handler(ctx)


def _mark_start_failed(e: BaseException) -> None:
    """켜다가 죽으면: 방금 설치한 버전이면 '시작 점검 실패'를 남겨 업데이트 배치가 이전 버전으로 되돌리게 한다 (12-10:
    설치가 덜 된 채 켜져 오류 창이 뜬 동안 프로그램이 살아 있어 되돌리기를 하지 못했다)."""
    try:
        from core.updater import Updater
        u = Updater()
        pend = u.pending()
        to = str(pend.get("to") or "")
        if to and u.build in (to, "dev"):            # 방금 설치한 버전 (설치가 덜 돼 버전 파일이 없으면 dev)
            u.mark_health(to, False, f"켜다가 오류: {type(e).__name__}: {e}"[:200])
    except Exception:  # noqa: BLE001
        pass


def main() -> None:
    if "--replay-worker" in sys.argv[1:]:            # 리플레이 작업 프로세스 (backtest/replay_worker.py): 창·엔진을 띄우지 않는다
        from backtest.replay_worker import serve
        raise SystemExit(serve())
    ap = argparse.ArgumentParser(description="토스증권 단타 자동매매")
    ap.add_argument("--mode", choices=["demo", "paper", "live"], default=None)
    ap.add_argument("--market", choices=["kr", "us", "both"], default="both", help="국내 / 미국 / 둘 다 (기본)")
    ap.add_argument("--browser", action="store_true", help="기본 브라우저로 UI 열기")
    ap.add_argument("--headless", action="store_true", help="UI 창 없이 실행")
    ap.add_argument("--port", type=int, default=None)
    ap.add_argument("--speed", type=float, default=None, help="데모 시계 배속 (기본 6)")
    ap.add_argument("--tray", action="store_true", help="창을 숨기고 트레이에서 시작 (Windows 자동 실행용)")
    try:
        Runner(ap.parse_args()).run()
    except BaseException as e:
        if not isinstance(e, (KeyboardInterrupt, SystemExit)):
            _mark_start_failed(e)
        raise


if __name__ == "__main__":
    main()
