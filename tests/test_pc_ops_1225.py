"""12-25: 자동 업데이트(잠금 중·장 닫힘·PC 미사용일 때만) · Windows 자동 실행 스위치 · 텔레그램 /save · 트레이로 시작."""
import asyncio
import time
from types import SimpleNamespace

import pytest

import main
from core import autostart
from core.clock import Phase
from notify.telegram_control import TelegramControl
from tests.test_update_defer import runner


class FakeReg:
    HKEY_CURRENT_USER, KEY_READ, KEY_SET_VALUE, REG_SZ = 1, 1, 2, 1

    def __init__(self):
        self.v = {}

    class _K:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def OpenKey(self, *a):
        return self._K()

    def CreateKeyEx(self, *a):
        return self._K()

    def QueryValueEx(self, k, name):
        if name not in self.v:
            raise FileNotFoundError(name)
        return self.v[name], 1

    def SetValueEx(self, k, name, res, typ, val):
        self.v[name] = val

    def DeleteValue(self, k, name):
        if name not in self.v:
            raise FileNotFoundError(name)
        del self.v[name]


# ------------------------------------------------------------------ Windows 자동 실행
def test_autostart_writes_one_run_entry_and_removes_duplicate_shortcut(tmp_path):
    reg, lnk, exe = FakeReg(), tmp_path / "DaytradeBot.lnk", r"C:\Users\홍 길동\AppData\Local\Programs\DaytradeBot\DaytradeBot.exe"
    assert autostart.state(reg, lnk, ok=True) == {"supported": True, "on": False, "tray": False, "via": ""}
    lnk.write_text("x")                                          # 설치할 때 '자동 실행'을 골랐던 PC: 바로가기가 이미 있다
    assert autostart.state(reg, lnk, ok=True) == {"supported": True, "on": True, "tray": False, "via": "lnk"}
    ok, msg = autostart.enable(reg, lnk, exe, ok=True)
    assert ok and reg.v["DaytradeBot"] == f'"{exe}" --tray' and not lnk.exists()      # 한 줄만 남긴다 (두 번 실행 방지)
    assert autostart.state(reg, lnk, ok=True) == {"supported": True, "on": True, "tray": True, "via": "run"}
    lnk.write_text("x")                                          # 업데이트가 바로가기를 다시 만든 경우
    assert autostart.heal(reg, lnk, exe, ok=True) and not lnk.exists()
    reg.v["DaytradeBot"] = '"D:\\old\\DaytradeBot.exe" --tray'      # 설치 위치가 바뀐 경우
    assert autostart.heal(reg, lnk, exe, ok=True) and reg.v["DaytradeBot"] == f'"{exe}" --tray'
    assert not autostart.heal(reg, lnk, exe, ok=True)             # 맞으면 건드리지 않음
    ok, _ = autostart.disable(reg, lnk, ok=True)
    assert ok and reg.v == {} and autostart.state(reg, lnk, ok=True)["on"] is False
    assert autostart.disable(reg, lnk, ok=True)[0]                # 이미 꺼져 있어도 오류가 아님
    assert not autostart.heal(reg, lnk, exe, ok=True)             # 꺼 둔 상태를 켜지 않는다


def test_autostart_unsupported_outside_windows_install():
    assert autostart.state(ok=False) == {"supported": False, "on": False, "tray": False, "via": ""}
    assert autostart.enable(ok=False)[0] is False and autostart.disable(ok=False)[0] is False


# ------------------------------------------------------------------ 자동 업데이트
@pytest.fixture(autouse=True)
def _upd_dir(tmp_path, monkeypatch):
    """업데이트 기록(told.json 등)은 시험마다 빈 폴더에."""
    import core.updater as cu
    monkeypatch.setattr(cu, "DATA_DIR", tmp_path / "upd")


def _auto_runner(monkeypatch, phase=Phase.CLOSED, locked=True, on=True):
    r = runner({})
    r.updater.latest = {"version": "1.1.45", "notes": "고침"}
    r.updater.ui_only, r.updater.prefetched = False, "1.1.45"
    for e in r.engines.values():
        e.schedule = SimpleNamespace(phase=lambda now, _p=phase: _p)
        e.clock = SimpleNamespace(now=lambda: None)
    monkeypatch.setattr(main, "live_lock", lambda: SimpleNamespace(on=locked))
    monkeypatch.setattr(main.Runner, "_auto_update_on", staticmethod(lambda: on))
    r._flags = []
    r._flag_write = lambda n: r._flags.append(n)
    r._flag_take = lambda n, age: (n in r._flags and not r._flags.remove(n))
    return r


@pytest.mark.parametrize("kw, idle, why", [
    ({}, 900.0, ""),                                              # 잠금 중 · 장 닫힘 · 15분 미사용 → 설치
    ({}, 120.0, "PC 사용 중"),
    ({"phase": Phase.TRADING}, 900.0, "장이 열려 있음"),
    ({"phase": Phase.PREOPEN}, 900.0, "장이 열려 있음"),            # 개장 준비 20분도 장으로 본다
    ({"phase": Phase.CLOSING_AUCTION}, 900.0, "장이 열려 있음"),
    ({"phase": Phase.AFTER}, 900.0, ""),
    ({"locked": False}, 900.0, "실거래 잠금이 풀려 있어 직접 누를 때만 설치"),
    ({"on": False}, 900.0, "자동 업데이트 꺼짐"),
    ({}, None, "PC 를 쓰는 중인지 알 수 없음"),
])
def test_auto_update_only_when_safe(monkeypatch, kw, idle, why):
    r = _auto_runner(monkeypatch, **kw)
    assert r._auto_update_why_not(idle) == why


def test_auto_update_waits_for_download_and_does_not_hammer(monkeypatch):
    r = _auto_runner(monkeypatch)
    r.updater.prefetched = ""
    assert r._auto_update_why_not(900.0) == "설치 파일을 받는 중"
    r.updater.prefetched = "1.1.45"
    r.updater.available = False
    assert r._auto_update_why_not(900.0) == "새 버전 없음"
    r.updater.available = True
    r._auto_tried_mark("1.1.45")
    assert r._auto_update_why_not(900.0) == "조금 전에 시도함"
    assert r._auto_update_why_not(900.0, now=time.time() + 6 * 3600 + 1) == ""
    r2 = main.Runner.__new__(main.Runner)                            # 프로그램이 다시 켜져도 시도 기록은 남아 있다
    assert r2._upd_told()["auto_ver"] == "1.1.45" and r2._upd_told()["auto_n"] == 1
    r._auto_tried_mark("1.1.45"); r._auto_tried_mark("1.1.45")       # 세 번 해도 안 되면 그만두고 텔레그램 안내로 넘긴다
    later = time.time() + 7 * 3600
    assert "직접 설치를 기다림" in r._auto_update_why_not(900.0, now=later)
    assert not r._auto_will_handle("1.1.45", later)
    r.updater.latest = {"version": "1.1.46"}                         # 다음 버전은 다시 처음부터
    r.updater.prefetched = "1.1.46"
    assert r._auto_update_why_not(900.0, now=later) == ""
    r._in_tray = True                                             # 사용 여부를 못 읽어도 트레이에 숨겨 둔 상태면 된다
    assert r._auto_update_why_not(None, now=later) == ""


async def test_auto_update_installs_and_leaves_marks_for_after_restart(monkeypatch):
    r = _auto_runner(monkeypatch)
    monkeypatch.setattr("core.idle.idle_seconds", lambda: 1200.0)
    assert await r._auto_update_step()
    await asyncio.sleep(0)
    assert r.updater.launched == 1 and set(r._flags) == {"auto.flag", "min.flag"}     # 창이 열려 있었으면 다시 켜진 뒤 최소화
    assert not await r._auto_update_step() and r.updater.launched == 1 and r._auto_why   # 설치 중에는 다시 하지 않는다
    r2 = _auto_runner(monkeypatch)                                                     # 다시 켜진 뒤(설치가 안 된 경우): 방금 시도했으면 쉰다
    assert not await r2._auto_update_step() and r2._auto_why == "조금 전에 시도함" and r2.updater.launched == 0
    r2._upd_file("told.json").unlink()
    r2._in_tray = True
    assert await r2._auto_update_step() and r2._flags == ["auto.flag"]                 # 트레이에 있었으면 트레이 표시는 닫을 때 남긴다
    r2._upd_file("told.json").unlink()
    r3 = _auto_runner(monkeypatch)
    monkeypatch.setattr("core.idle.idle_seconds", lambda: 30.0)
    assert not await r3._auto_update_step() and r3.updater.launched == 0 and r3._auto_why == "PC 사용 중"


async def test_auto_update_failure_clears_marks_and_backs_off(monkeypatch):
    r = _auto_runner(monkeypatch)
    monkeypatch.setattr("core.idle.idle_seconds", lambda: 1200.0)

    async def boom():
        raise RuntimeError("받지 못함")
    r.updater.download = boom
    assert not await r._auto_update_step() and r._flags == []
    assert r._auto_update_why_not(1200.0) == "조금 전에 시도함"


def test_notice_is_held_back_while_auto_update_can_handle_it(monkeypatch):
    r = main.Runner.__new__(main.Runner)
    monkeypatch.setattr(main, "live_lock", lambda: SimpleNamespace(on=True))
    monkeypatch.setattr(main.Runner, "_auto_update_on", staticmethod(lambda: True))
    t0 = time.time()
    assert r._auto_will_handle("1.1.45", t0)                       # 처음 본 뒤 12시간은 알아서 설치되길 기다린다
    assert r._auto_will_handle("1.1.45", t0 + 11 * 3600)
    assert not r._auto_will_handle("1.1.45", t0 + 12 * 3600 + 1)   # 그래도 안 됐으면 텔레그램으로 알린다
    assert r._auto_will_handle("1.1.46", t0 + 13 * 3600)           # 새 버전은 다시 처음부터
    r._upd_told_save("1.1.46", t0)                                 # 알린 기록을 남겨도 처음 본 때는 지워지지 않는다
    assert r._upd_told()["seen_ver"] == "1.1.46"
    monkeypatch.setattr(main, "live_lock", lambda: SimpleNamespace(on=False))
    assert not r._auto_will_handle("1.1.46", t0)                   # 잠금이 풀려 있으면 자동 설치를 안 하므로 바로 알림


# ------------------------------------------------------------------ 설정 > PC 운영
async def test_pc_settings_toggle_auto_update_and_backup(tmp_path, monkeypatch):
    env = {}
    monkeypatch.setattr(main, "set_env_value", lambda p, k, v: (env.__setitem__(k, v), monkeypatch.setenv(k, v)))
    monkeypatch.setattr(main, "DATA_DIR", tmp_path)
    monkeypatch.delenv("AUTO_UPDATE", raising=False)
    r = main.Runner.__new__(main.Runner)
    r.updater = SimpleNamespace(build="1.1.44", installable=False)
    st = await r.handle_pc({"action": "status"})
    assert st["ok"] and st["auto_update"] is True and st["autostart"]["supported"] is False and st["backup"]["n"] == 0
    st = await r.handle_pc({"action": "auto_update", "on": False})
    assert env["AUTO_UPDATE"] == "0" and st["auto_update"] is False and "직접 누를 때만" in st["msg"]
    st = await r.handle_pc({"action": "auto_update", "on": True})
    assert env["AUTO_UPDATE"] == "1" and st["auto_update"] is True
    st = await r.handle_pc({"action": "backup"})
    assert st["ok"] and st["backup"]["n"] == 1 and "백업했습니다" in st["msg"]
    st = await r.handle_pc({"action": "autostart", "on": True})    # 설치판이 아니면 켜지 못한다고 알려 준다
    assert not st["ok"] and "설치형" in st["msg"]


async def test_autostart_is_asked_once_by_telegram_and_not_switched_on_silently(monkeypatch):
    env = {}
    monkeypatch.setattr(main, "set_env_value", lambda p, k, v: (env.__setitem__(k, v), monkeypatch.setenv(k, v)))
    monkeypatch.delenv("AUTOSTART_ASKED", raising=False)
    state = {"supported": True, "on": False, "tray": False, "via": ""}
    done = []
    monkeypatch.setattr(autostart, "state", lambda: dict(state))
    monkeypatch.setattr(autostart, "enable", lambda: (done.append(1), (True, "Windows 를 켜면 트레이에서 자동으로 시작합니다"))[1])
    r = main.Runner.__new__(main.Runner)
    tg = TelegramControl("1:x", "777", {})
    calls = []

    async def api(method, **p):
        calls.append((method, p))
        return {"message_id": 5} if method == "sendMessage" else True
    tg._api = api
    r._tg = r._tg_wire(tg)
    assert await r._autostart_ask() and done == [] and env["AUTOSTART_ASKED"] == "1"      # 묻기만 하고 켜지 않는다
    kb = calls[0][1]["reply_markup"]["inline_keyboard"][0]
    assert [b["text"] for b in kb] == ["켜기", "나중에"] and "자동으로 실행할까요" in calls[0][1]["text"]
    assert not await r._autostart_ask()                              # 한 번만 묻는다
    cq = lambda d: {"id": "q", "data": d, "message": {"message_id": 5, "chat": {"id": 777}}}   # noqa: E731
    await tg.handle_button(cq("a:kautostart"))
    out = await tg.handle_button(cq("y:kautostart"))
    assert done == [1] and "트레이에서 자동으로 시작" in out
    monkeypatch.delenv("AUTOSTART_ASKED", raising=False)
    state["on"] = True                                               # 이미 켜져 있으면 묻지 않는다
    assert not await r._autostart_ask()


# ------------------------------------------------------------------ 트레이로 시작 · 자동 업데이트 뒤 최소화
def test_tray_start_flag_and_minimize_after_auto_update(tmp_path, monkeypatch):
    import core.updater as cu
    monkeypatch.setattr(cu, "DATA_DIR", tmp_path)
    monkeypatch.setattr(main.threading, "Timer", lambda s, fn: SimpleNamespace(start=fn))
    went, mini = [], []
    r = main.Runner.__new__(main.Runner)
    r._tray_ok = lambda: True
    r.to_tray = lambda: went.append(1)
    r._winapi = SimpleNamespace(minimize=lambda: mini.append(1))
    r.args = SimpleNamespace(tray=False)
    r._restore_tray()
    assert went == [] and mini == []                                 # 평소 시작: 창 그대로
    r.args = SimpleNamespace(tray=True)                              # Windows 자동 실행(--tray)
    r._restore_tray()
    assert went == [1] and mini == []
    r.args = SimpleNamespace(tray=False)
    r._flag_write("min.flag")                                        # 창이 열린 채 자동 업데이트 → 작업 표시줄로
    r._restore_tray()
    assert went == [1] and mini == [1]
    r._restore_tray()
    assert mini == [1]                                               # 표시는 한 번만


def test_second_launch_from_autostart_exits_quietly(monkeypatch):
    shown = []
    monkeypatch.setattr(main, "already_running", lambda port: True)
    monkeypatch.setattr(main, "notify_already_running", lambda: shown.append(1))
    monkeypatch.setattr(main.sys, "frozen", True, raising=False)
    monkeypatch.setattr("time.sleep", lambda s: None)
    for tray, n in ((True, 0), (False, 1)):
        r = main.Runner.__new__(main.Runner)
        r.args = SimpleNamespace(tray=tray)
        r.settings = SimpleNamespace(ui_port=1)
        r.run()
        assert len(shown) == n


# ------------------------------------------------------------------ 텔레그램 /save
def test_parse_won():
    P = main.Runner._parse_won
    assert (P("5000"), P("5,000원"), P("1만"), P("1.5만"), P("5천"), P(" 20000 ")) == (5000, 5000, 10000, 15000, 5000, 20000)
    assert P("많이") is None and P("") is None
    # 12-25: '1만5천원' 처럼 붙여 쓴 금액도 읽는다. 음수·지수 표기·글자 섞인 것은 읽지 않는다
    assert (P("1만5천"), P("1만 5천원"), P("1만5000"), P("2만 5,000원")) == (15000, 15000, 15000, 25000)
    assert all(P(t) is None for t in ("-5000", "1e9", "5k", "3000won", "만원", "천", "1만만", "99999999999999"))


async def test_telegram_save_sets_manual_amount_after_confirm(settings, tmp_path, monkeypatch):
    from engine import Engine
    from tests.test_order_test import FakeToss
    import backtest.auto_tune as at, backtest.walkforward as wf, config.settings as cs
    for mod in (at, wf, cs):
        monkeypatch.setattr(mod, "DATA_DIR", tmp_path)
    settings.mode = "demo"
    e = Engine(settings)
    try:
        e.mode = "live"
        e.trading = e.md = FakeToss()
        await e.command("save_config", {"on": True, "auto": True})
        r = main.Runner.__new__(main.Runner)
        r.engines = {"KR": e}
        tg = TelegramControl("1:x", "777", r.engines)
        calls = []

        async def api(method, **p):
            calls.append((method, p))
            return {"message_id": 5} if method == "sendMessage" else True
        tg._api = api
        tg._started = 0
        r._tg = r._tg_wire(tg)
        msg = lambda s: {"chat": {"id": 777}, "text": s, "date": 10}          # noqa: E731
        assert "'/save 5000'" in await tg.handle(msg("/save"))                 # 금액 없이 보내면 쓰는 법
        assert "읽지 못했습니다" in await tg.handle(msg("/save 많이"))
        assert "읽지 못했습니다" in await tg.handle(msg("/save 100"))            # 1,000원 미만
        await tg.handle(msg("/save 5천"))
        text = calls[-1][1]["text"]
        pid = calls[-1][1]["reply_markup"]["inline_keyboard"][0][0]["callback_data"].split(":", 1)[1]
        assert "5,000원으로 바꿀까요" in text and e.saver.view()["amount"] != 5000  # 버튼을 누르기 전에는 그대로
        cq = lambda d: {"id": "q", "data": d, "message": {"message_id": 5, "chat": {"id": 777}}}   # noqa: E731
        await tg.handle_button(cq(f"a:{pid}"))
        out = await tg.handle_button(cq(f"y:{pid}"))
        v = e.saver.view()
        assert v["amount"] == 5000 and v["manual"] and "하루 5,000원으로 정했습니다" in out
        assert "이미 그렇게" in await tg.handle(msg("/save 5000"))
        await tg.handle(msg("/save auto"))
        pid = calls[-1][1]["reply_markup"]["inline_keyboard"][0][0]["callback_data"].split(":", 1)[1]
        await tg.handle_button(cq(f"a:{pid}"))
        await tg.handle_button(cq(f"y:{pid}"))
        v = e.saver.view()
        assert v["auto"] and not v["manual"]
        assert "/save 5000" in tg.saver_text()
    finally:
        e.db.close()


async def test_daily_backup_step_and_cache_upkeep_only_when_markets_closed(tmp_path, monkeypatch):
    from core import backup as B
    from tests.test_backup_1225 import _data
    d = _data(tmp_path)
    monkeypatch.setattr(main, "DATA_DIR", d)
    r = main.Runner.__new__(main.Runner)
    r.settings = SimpleNamespace(mode="paper")
    r.updater = SimpleNamespace(build="1.1.174")
    closed = {"v": False}
    r._markets_closed = lambda: closed["v"]
    await r._backup_step()
    assert len(B.list_backups(d)) == 1                               # 백업이 없으면 바로 하나
    con = __import__("sqlite3").connect(d / "daytrade.sqlite3")
    count = lambda: con.execute("SELECT count(*) FROM candles_cache WHERE interval='1m'").fetchone()[0]   # noqa: E731
    assert count() == 2                                              # 장이 열려 있으면 캐시 정리는 미룬다
    await r._backup_step()
    assert len(B.list_backups(d)) == 1 and count() == 2              # 같은 날 다시 만들지 않는다
    closed["v"] = True
    await r._backup_step()
    assert count() == 1 and r._upkeep_day                            # 장이 닫히면 하루 한 번 정리
    con.close()
    r.settings = SimpleNamespace(mode="demo")                        # 데모는 백업하지 않는다
    for p in B.list_backups(d):
        p.unlink()
    await r._backup_step()
    assert B.list_backups(d) == []
