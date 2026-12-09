"""텔레그램 제안 버튼 (12-09): 수락은 한 번 더 눌러야 실행, 거절, 다른 대화방 무시, 만료."""
from notify.telegram_control import TelegramControl


def _tc():
    t = TelegramControl("1:x", "777", {})
    calls = []

    async def api(method, **p):
        calls.append((method, p))
        return {"message_id": 5} if method == "sendMessage" else True
    t._api = api
    return t, calls


def _cq(data, chat="777"):
    return {"id": "q1", "data": data, "message": {"message_id": 5, "chat": {"id": int(chat)}}}


async def test_accept_needs_second_tap_and_runs_once():
    t, calls = _tc()
    ran = []

    async def acc():
        ran.append("ok")
        return "적용했습니다"

    async def dec():
        return "거절"
    pid = await t.propose("제안", acc, dec)
    kb = calls[0][1]["reply_markup"]["inline_keyboard"][0]
    assert [b["text"] for b in kb] == ["수락", "거절"]
    assert await t.handle_button(_cq(f"a:{pid}", chat="999")) is None          # 다른 대화방은 무시
    assert await t.handle_button(_cq(f"a:{pid}")) == "확인 대기" and ran == []
    assert await t.handle_button(_cq(f"y:{pid}")) == "적용했습니다" and ran == ["ok"]
    assert await t.handle_button(_cq(f"y:{pid}")) == "만료" and ran == ["ok"]   # 두 번 실행되지 않음


async def test_decline_and_cancel():
    t, calls = _tc()

    async def acc():
        return "x"

    async def dec():
        return "30일 동안 묻지 않음"
    pid = await t.propose("제안", acc, dec, "거절 (30일)")
    assert await t.handle_button(_cq(f"a:{pid}")) == "확인 대기"
    assert await t.handle_button(_cq(f"c:{pid}")) == "취소"
    assert await t.handle_button(_cq(f"y:{pid}")) == "확인 만료"               # 취소 뒤 '정말 수락'은 무효
    assert await t.handle_button(_cq(f"d:{pid}")) == "30일 동안 묻지 않음"


async def test_runner_proposal_accept_applies_command():
    from types import SimpleNamespace
    import main as M
    r = object.__new__(M.Runner)
    got = []

    class E:
        async def command(self, cmd, arg=None):
            got.append((cmd, arg))
            return {"ok": True}

        def log(self, *a):
            pass
    r.engines = {"KR": E()}
    items = [{"key": "hold_plan", "title": "장기 모으기 시작", "detail": "d", "why": ["w"], "from": "국내 주문가능", "to": "장기 모으기",
              "action": {"kind": "cmd", "market": "KR", "cmd": "save_config", "arg": {"on": True}, "decline": True}}]
    r.alloc = SimpleNamespace(items=list(items), mark_swept=lambda *a: None, decline=lambda k: got.append(("decline", k)),
                              dismiss=lambda k, d: None)
    tg, calls = _tc()
    assert await r._propose_tg(tg, items[0])
    pid = next(iter(tg._props))
    await tg.handle_button(_cq(f"a:{pid}"))
    out = await tg.handle_button(_cq(f"y:{pid}"))
    assert got == [("save_config", {"on": True})] and r.alloc.items == [] and "적용" in out
    assert "💰 자금 배분 제안" in calls[0][1]["text"]


async def test_button_still_works_after_restart():
    """프로그램을 다시 켜면 메모리의 버튼 기록이 없어진다 → 버튼에 담긴 제안 이름으로 지금 제안을 찾아 실행."""
    t, calls = _tc()
    ran = []

    async def acc():
        ran.append(1)
        return "적용했습니다"

    async def dec():
        return "거절"
    t.resolver = lambda key: (acc, dec, "거절") if key == "hold_plan" else None
    assert await t.handle_button(_cq("a:khold_plan")) == "확인 대기"
    assert await t.handle_button(_cq("y:khold_plan")) == "적용했습니다" and ran == [1]
    assert await t.handle_button(_cq("a:kgone")) == "만료"                       # 이미 사라진 제안
