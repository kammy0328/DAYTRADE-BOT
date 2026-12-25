"""12-25: 새 버전을 텔레그램으로 알리고 '지금 업데이트' 버튼으로 설치한다 (PC 가 이틀 동안 옛 버전에 머물렀다).
트레이에 숨겨 둔 채 업데이트하면 다시 켜진 뒤에도 트레이로 돌아간다."""
import asyncio
import time
from types import SimpleNamespace

import pytest

import main
from notify.telegram_control import MENU_KB, TelegramControl
from tests.test_update_defer import runner


@pytest.fixture
def upd_dir(tmp_path, monkeypatch):
    import core.updater as cu
    monkeypatch.setattr(cu, "DATA_DIR", tmp_path)
    from notify import mute
    mute.reset_for_test(tmp_path / "notify_mute.json")
    return tmp_path / "update"


def _tc():
    t = TelegramControl("1:x", "777", {})
    calls = []

    async def api(method, **p):
        calls.append((method, p))
        return {"message_id": 5} if method == "sendMessage" else True
    t._api = api
    return t, calls


def _cq(data):
    return {"id": "q1", "data": data, "message": {"message_id": 5, "chat": {"id": 777}}}


def _runner(pos=None, **kw):
    r = runner(pos or {}, **kw)
    r.updater.latest = {"version": "1.1.45", "notes": "장기 모으기 다음 매수 예상 · 멈춤 수정"}
    r.updater.ui_only = False
    tg, calls = _tc()
    r._tg = r._tg_wire(tg)
    r._tg_ask = r._tg_sell = r._tg_hide = None
    return r, tg, calls


def test_wire_sets_every_hook():
    r = main.Runner.__new__(main.Runner)
    tg = r._tg_wire(TelegramControl("1:x", "777", {}))
    assert all(getattr(tg, n) is not None for n in ("on_ask", "on_sell", "on_hide", "on_paper", "on_update", "resolver"))
    assert any(b["callback_data"] == "menu:update" for row in MENU_KB["inline_keyboard"] for b in row)


async def test_new_version_is_told_once_with_button_and_installs_on_second_tap(upd_dir):
    r, tg, calls = _runner()
    assert r._update_due("1.1.45", time.time(), 9) and not r._update_due("1.1.45", time.time(), 3)     # 밤에는 쉼
    assert await r._update_notice(force=True)
    text, kb = calls[0][1]["text"], calls[0][1]["reply_markup"]["inline_keyboard"][0]
    assert "v1.1.45" in text and "지금 v1.1.44" in text and "바뀐 점: 장기 모으기" in text
    assert [b["text"] for b in kb] == ["지금 업데이트", "나중에"] and kb[0]["callback_data"] == "a:kupd"
    assert not r._update_due("1.1.45", time.time(), 9)                 # 같은 버전은 하루 뒤에만 다시
    assert not r._update_due("1.1.46", time.time(), 9)                 # 다른 버전도 3시간 안에는 쉼
    assert r._update_due("1.1.46", time.time() + 3 * 3600 + 1, 9) and r._update_due("1.1.45", time.time() + 86401, 9)
    assert await tg.handle_button(_cq("a:kupd")) == "확인 대기" and r.updater.launched == 0       # 한 번 눌러서는 설치 안 함
    out = await tg.handle_button(_cq("y:kupd"))
    await asyncio.sleep(0)
    assert r.updater.launched == 1 and "업데이트를 설치합니다" in out and r._upd_close_delay == 4.0
    assert (upd_dir / "tg.flag").exists()


async def test_button_still_works_after_restart_and_later_does_nothing(upd_dir):
    r, tg, calls = _runner()
    assert await tg.handle_button(_cq("d:kupd")) and r.updater.launched == 0        # 다시 켠 뒤 '나중에'
    assert await tg.handle_button(_cq("a:kupd")) == "확인 대기"                       # 다시 켠 뒤에도 버튼이 살아 있다
    await tg.handle_button(_cq("y:kupd"))
    assert r.updater.launched == 1


async def test_update_command_and_menu_button(upd_dir):
    r, tg, calls = _runner()
    assert await tg._dispatch("/update") == "" and "지금 업데이트" in str(calls[-1][1]["reply_markup"])
    n = len(calls)
    await tg.handle_button(_cq("menu:update"))
    assert any(c[0] == "sendMessage" and "새 버전 v1.1.45" in c[1]["text"] for c in calls[n:])
    r.updater.available = False
    assert "이미 최신 버전입니다" in await tg._dispatch("/update")


async def test_quiet_when_muted_or_not_installable_or_nothing_new(upd_dir, monkeypatch):
    from notify.mute import set_muted
    r, tg, calls = _runner()
    monkeypatch.setattr(r, "_update_due", lambda *a: True)
    r.updater.installable = False
    assert not await r._update_notice()
    r.updater.installable = True
    set_muted("UPDATE", True)
    assert not await r._update_notice() and calls == []
    set_muted("UPDATE", False)
    assert await r._update_notice() and len(calls) == 1
    r.updater.available = False
    assert not await r._update_notice()


async def test_held_live_position_defers_and_says_so(upd_dir):
    r, tg, calls = _runner({"005930": 1})
    assert "실제 보유 1종목" in r._update_text()
    await r._update_notice(force=True)
    await tg.handle_button(_cq("a:kupd"))
    out = await tg.handle_button(_cq("y:kupd"))
    assert r.updater.launched == 0 and r._upd_pending and "자동으로 설치" in out
    assert (upd_dir / "tg.flag").exists()                  # 나중에 설치돼도 결과는 텔레그램으로 알려 준다


def test_tray_flag_brings_window_back_to_tray_after_update(upd_dir, monkeypatch):
    r = main.Runner.__new__(main.Runner)
    r._in_tray = False
    r._tray_flag_write()
    assert not (upd_dir / "tray.flag").exists() and not r._tray_flag_take()           # 창이 보이던 중이면 그대로 창으로
    r._in_tray = True
    r._tray_flag_write()
    assert (upd_dir / "tray.flag").exists()
    went = []
    r._tray_ok = lambda: True
    r.to_tray = lambda: went.append(1)
    monkeypatch.setattr(main.threading, "Timer", lambda s, fn: SimpleNamespace(start=fn))
    r._restore_tray()
    assert went == [1] and not (upd_dir / "tray.flag").exists()
    r._restore_tray()
    assert went == [1]                                                                 # 표시는 한 번만 쓴다
    (upd_dir / "tray.flag").write_text(str(time.time() - 3600), encoding="utf-8")      # 오래된 표시는 무시
    r._restore_tray()
    assert went == [1]


async def test_result_is_told_after_restart_and_rollback_notice_too(upd_dir, monkeypatch):
    sent = []
    r = main.Runner.__new__(main.Runner)
    r._engines_up, r._stop_evt, r.issues, r.engines = True, asyncio.Event(), [], {}

    async def tg_send(kind, msgs):
        sent.append((kind, msgs))
    r._tg_send = tg_send

    async def fast(_):
        return None
    monkeypatch.setattr(main.asyncio, "sleep", fast)
    r.updater = SimpleNamespace(build="1.1.45", notice="", pending=lambda: {"to": "1.1.45", "from": "1.1.44"},
                                mark_health=lambda *a: None, clear_pending=lambda: None, prune=lambda: 0)
    await r._post_update_check()
    assert sent == []                                      # 앱 화면에서 누른 업데이트는 알리지 않음
    r._flag_write("tg.flag")                               # 텔레그램 버튼으로 시작한 업데이트
    await r._post_update_check()
    assert sent and sent[0][0] == "UPDATE" and "v1.1.45 로 업데이트했습니다 (이전 v1.1.44)" in sent[0][1][0]
    sent.clear()
    await r._post_update_check()
    assert sent == []                                      # 표시는 한 번만
    r.updater = SimpleNamespace(build="1.1.44", notice="새 버전 v1.1.45 이 시작 점검을 통과하지 못해 v1.1.44 로 되돌렸습니다 (x)",
                                pending=lambda: {})
    await r._post_update_check()
    assert sent and "되돌렸습니다" in sent[0][1][0]
