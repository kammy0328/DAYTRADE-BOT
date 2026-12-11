"""설정 > 토스 허용 IP: 형식 확인 · 저장 · 비우면 비교 끔 · 일치하면 신규 진입 다시 허용. 실행 모드 바꾸기는 없앰."""
import asyncio
from types import SimpleNamespace

import main
from core.keystore import KeyStore


def _runner(tmp_path, now_ip):
    store = KeyStore(tmp_path / "keys.bin")

    class _Gate:
        async def save_keys(self, keys, pw="", clear=()):
            store.save(keys, clear=clear)
            return {"ok": True}
    risk = SimpleNamespace(auto_hold="허용 IP 불일치")
    eng = SimpleNamespace(risk=risk, status_msg="x", log=lambda *a: None)
    sec = SimpleNamespace(allowed_ip="")
    r = SimpleNamespace(_secrets={"allowed_ip": "10.0.0.1"}, _gate=_Gate(), engines={"KR": eng},
                        settings=SimpleNamespace(secrets=sec), settings_by_market={"KR": SimpleNamespace(secrets=sec)})
    return r, store, eng


def test_save_validates_and_clears_hold(tmp_path, monkeypatch):
    async def fake_ip():
        return "203.0.113.7"
    monkeypatch.setattr(main, "public_ip", fake_ip)
    r, store, eng = _runner(tmp_path, "203.0.113.7")
    bad = asyncio.run(main.Runner.handle_allowed_ip(r, {"action": "save", "ip": "999.1.1.1"}))
    assert not bad["ok"]
    ok = asyncio.run(main.Runner.handle_allowed_ip(r, {"action": "save", "ip": " 203.0.113.7 "}))
    assert ok["ok"] and ok["match"] and store.load()["allowed_ip"] == "203.0.113.7"
    assert eng.risk.auto_hold == "" and r.settings.secrets.allowed_ip == "203.0.113.7"
    st = asyncio.run(main.Runner.handle_allowed_ip(r, {"action": "status"}))
    assert st["ip"] == "203.0.113.7" and st["now"] == "203.0.113.7"


def test_mismatch_holds_and_empty_clears(tmp_path, monkeypatch):
    async def fake_ip():
        return "198.51.100.2"
    monkeypatch.setattr(main, "public_ip", fake_ip)
    r, store, eng = _runner(tmp_path, "198.51.100.2")
    eng.risk.auto_hold = ""
    asyncio.run(main.Runner.handle_allowed_ip(r, {"action": "save", "ip": "203.0.113.7"}))
    assert eng.risk.auto_hold == "허용 IP 불일치"
    out = asyncio.run(main.Runner.handle_allowed_ip(r, {"action": "save", "ip": ""}))
    assert out["ok"] and "allowed_ip" not in store.load() and eng.risk.auto_hold == ""


def test_run_mode_route_removed():
    import inspect
    from ui import server
    assert "/api/mode" not in inspect.getsource(server)


# 문서용 예시 주소 (RFC 5737)
_NOW = ".".join(["198", "51", "100", "2"])
_SAVED = ".".join(["203", "0", "113", "7"])


class _Client:
    def __init__(self, token="t", blocked=False, left=3600.0):
        self._token, self.ip_blocked, self._left = token, blocked, left

    def token_expires_in(self):
        return self._left


def test_toss_accepts():
    assert main.toss_accepts(_Client())
    assert not main.toss_accepts(None)
    assert not main.toss_accepts(_Client(token=""))
    assert not main.toss_accepts(_Client(blocked=True))
    assert not main.toss_accepts(_Client(left=0))


def test_mismatch_but_toss_accepts_keeps_trading(tmp_path, monkeypatch):
    """12-11: 공인 IP 조회값이 저장값과 달라도 토스가 토큰을 내주고 주문을 받으면 신규 진입을 막지 않는다."""
    async def fake_ip():
        return _NOW
    monkeypatch.setattr(main, "public_ip", fake_ip)
    r, store, eng = _runner(tmp_path, _NOW)
    r._shared = _Client()
    out = asyncio.run(main.Runner.handle_allowed_ip(r, {"action": "save", "ip": _SAVED}))
    assert out["ok"] and out["match"] and eng.risk.auto_hold == ""
    r._shared = _Client(blocked=True)
    asyncio.run(main.Runner.handle_allowed_ip(r, {"action": "save", "ip": _SAVED}))
    assert eng.risk.auto_hold == "허용 IP 불일치"
