"""12-23 '알림 계속 받기 안 받기' 버튼: 종류별로 끄고 켠다. 장애·안전 경고는 끌 수 없다."""
from notify import mute
from notify.telegram import Notifier
from notify.telegram_control import TelegramControl
from tests.test_tg_buttons import _cq, _tc


def _n():
    n = object.__new__(Notifier)
    n.market_label, n.mode, n.detail, n.enabled, n._last, n.sent, n._session = "국내", "live", False, False, {}, [], None
    n.quiet = True
    return n


async def test_mute_blocks_kind_and_keeps_critical(tmp_path):
    mute.reset_for_test(tmp_path / "m.json")
    n = _n()
    await n.send("SAVE_CASH", "입금 필요", 0)
    assert len(n.sent) == 1
    assert mute.set_muted("SAVE_CASH", True) and mute.muted("SAVE_CASH")
    await n.send("SAVE_CASH", "입금 필요", 0)
    assert len(n.sent) == 1
    assert not mute.set_muted("IP_BLOCKED", True) and not mute.muted("IP_BLOCKED")
    mute.reset_for_test(tmp_path / "m.json")                       # 다시 읽어도 유지
    assert mute.muted("SAVE_CASH") and {k["kind"]: k["on"] for k in mute.view()}["SAVE_CASH"] is False
    mute.reset_for_test(None)


def test_keyboard_toggles():
    assert mute.keyboard("FILL")["inline_keyboard"][0][0]["callback_data"] == "mute:FILL"
    assert mute.keyboard("FILL", True)["inline_keyboard"][0][0]["callback_data"] == "unmute:FILL"
    assert mute.keyboard("KILL_SWITCH") is None


async def test_telegram_button_mutes_and_unmutes(tmp_path):
    mute.reset_for_test(tmp_path / "m.json")
    t, calls = _tc()
    out = await t.handle_button(_cq("mute:FILL"))
    assert "받지 않습니다" in out and mute.muted("FILL")
    kb = [p for m, p in calls if m == "editMessageReplyMarkup"][-1]["reply_markup"]
    assert kb["inline_keyboard"][0][0]["callback_data"] == "unmute:FILL"
    await t.handle_button(_cq("unmute:FILL"))
    assert not mute.muted("FILL")
    assert await t.handle_button(_cq("mute:HALT")) is None and not mute.muted("HALT")
    mute.reset_for_test(None)
