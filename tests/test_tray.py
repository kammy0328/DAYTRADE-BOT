"""트레이: 창 숨기기·다시 열기·종료 흐름 (pystray 대신 가짜), 상태 문구, 토스 실시간 연결 표시."""
import time
from types import SimpleNamespace

import main
from core import tray as tray_mod


class _Win:
    def __init__(self):
        self.calls = []

    def hide(self):
        self.calls.append("hide")

    def show(self):
        self.calls.append("show")

    def restore(self):
        self.calls.append("restore")

    def destroy(self):
        self.calls.append("destroy")

    def evaluate_js(self, js):
        self.calls.append("ask")


def _runner(busy):
    eng = SimpleNamespace(risk=SimpleNamespace(manual_pause=False), pf=SimpleNamespace(positions={"114800": 1}))
    r = SimpleNamespace(_win=_Win(), engines={"KR": eng}, settings=SimpleNamespace(mode="live"),
                        _busy_for_close=lambda: busy, request_stop=lambda: None)
    api = main.WindowApi()
    api._win = r._win
    r._winapi = api
    for n in ("to_tray", "from_tray", "_tray_quit", "_tray_status", "_on_closing", "_tray_ok"):
        setattr(r, n, getattr(main.Runner, n).__get__(r))
    return r


def test_to_tray_and_back(monkeypatch):
    shown = []

    class FakeTray:
        def __init__(self, title, icon, on_open, on_quit, status=None):
            self.on_open, self.on_quit, self.status, self.error = on_open, on_quit, status, ""

        @staticmethod
        def available():
            return True

        def show(self):
            shown.append(self.status())
            return True

        def hide(self):
            shown.append("hidden")

        def notify(self, msg, title=""):
            shown.append("notified")
    monkeypatch.setattr(tray_mod, "Tray", FakeTray)
    r = _runner(busy=True)
    out = r.to_tray()
    assert out["ok"] and r._win.calls == ["hide"] and shown[0] == "실거래 자동 매매 중 · 보유 1종목"
    r._tray.on_quit()                       # 매매 중이면 창을 보이고 확인창 (최대화는 풀지 않음)
    assert "show" in r._win.calls and "restore" not in r._win.calls and r._win.calls[-1] == "ask" and "hidden" in shown


def test_tray_unavailable(monkeypatch):
    monkeypatch.setattr(tray_mod.Tray, "available", staticmethod(lambda: False))
    r = _runner(busy=False)
    assert not r.to_tray()["ok"] and r._win.calls == []


def test_ws_status_grace_then_warn():
    from broker.toss_client import TossClient
    c = TossClient.__new__(TossClient)
    c.secrets = SimpleNamespace(client_id="a", client_secret="b")
    c.ip_blocked, c.auth_error, c._token = False, "", "t"
    c.conn = SimpleNamespace(connected=False, down_since_mono=time.monotonic() - 5)
    assert c.status()["state"] == "reconn"
    c.conn.down_since_mono = time.monotonic() - 185
    st = c.status()
    assert st["state"] == "ws" and "3분째" in st["label"]
    c.conn.connected = True
    assert c.status()["state"] == "ok"


def test_toggle_uses_actual_state_offwindows():
    api = main.WindowApi()
    w = _Win()
    w.maximize = lambda: w.calls.append("max")
    api._win = w
    api._max = False                         # 실제로 원래 크기
    assert api.toggle_maximize() is True and w.calls == ["max"] and api.is_max
    assert api.toggle_maximize() is False and w.calls[-1] == "restore"


def test_close_button_and_alt_f4_go_to_tray(monkeypatch):
    """12-23: ✕ 를 누르면 앱이 완전히 꺼져 가상 매매까지 멈췄다 → 숨겨진 아이콘으로 숨기고, 트레이 '종료'만 끈다."""
    from core import tray as tray_mod
    shown = []

    class FakeTray:
        def __init__(self, title, icon, on_open, on_quit, status=None):
            self.on_open, self.on_quit, self.status, self.error = on_open, on_quit, status, ""

        @staticmethod
        def available():
            return True

        def show(self):
            return True

        def hide(self):
            shown.append("hidden")

        def notify(self, msg, title=""):
            shown.append(msg)
    monkeypatch.setattr(tray_mod, "Tray", FakeTray)
    r = _runner(busy=False)
    assert r._on_closing() is False                       # Alt+F4·작업 표시줄 닫기도 끄지 않음
    import time as _t
    for _ in range(50):
        if r._win.calls:
            break
        _t.sleep(0.02)
    assert r._win.calls[:1] == ["hide"] and any("숨겨진 아이콘" in str(x) for x in shown)
    r._tray.on_quit()                                     # 매매 안 하는 중 → 정말 끈다
    assert getattr(r, "_allow_close", False) and r._on_closing() is True
