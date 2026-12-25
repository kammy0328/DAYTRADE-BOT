"""텔레그램 '제주항공 절반 매도' (12-14): 말 알아듣기, 세 번째 버튼(절반 매도)도 두 번 눌러야 실행."""
from notify.telegram_control import TelegramControl, is_sell_text, parse_sell
from tests.test_tg_buttons import _cq, _tc


def test_parse_sell_words():
    assert parse_sell("제주항공 절반 매도") == ("제주항공", 0.5, None)
    assert parse_sell("손오공 30% 팔아") == ("손오공", 0.3, None)
    assert parse_sell("삼성전자 10주 매도") == ("삼성전자", None, 10)
    assert parse_sell("KODEX 인버스 다 팔아") == ("KODEX 인버스", 1.0, None)
    assert parse_sell("제주항공 매도") == ("제주항공", None, None)
    assert is_sell_text("제주항공 반 팔아줘") and is_sell_text("인버스 청산")
    for q in ("오늘 왜 장기투자 안 사?", "제주항공 팔까?", "왜 인버스 매도 안 했어", "인버스 매도 안 해"):
        assert not is_sell_text(q), q


def test_parse_sell_reads_whole_words_1225():
    """12-25: 글자를 어디서든 지우던 탓에 이름이 깨지고('모두투어' → '투어' + 전부), 숫자를 잘못 읽었다('0.5주' → 5주)."""
    assert parse_sell("모두투어 매도") == ("모두투어", None, None)
    assert parse_sell("모두투어 모두 매도") == ("모두투어", 1.0, None)
    assert parse_sell("HL만도 전부 매도") == ("HL만도", 1.0, None)
    assert parse_sell("현대해상 절반 팔아줘") == ("현대해상", 0.5, None)
    assert parse_sell("Russell 2000 전부 매도") == ("Russell 2000", 1.0, None)
    assert parse_sell("에코프로 10주만 팔아") == ("에코프로", None, 10)
    # 붙여 쓴 말, 군말
    assert parse_sell("제주항공매도") == ("제주항공", None, None)
    assert parse_sell("제주항공 전부매도") == ("제주항공", 1.0, None)
    assert parse_sell("제주항공 반팔아") == ("제주항공", 0.5, None)
    assert parse_sell("제주항공 지금 바로 시장가로 다 팔아줘") == ("제주항공", 1.0, None)
    assert parse_sell("오늘 인버스 정리해줘") == ("인버스", None, None)
    # 양을 잘못 읽지 않는다: 소수점 주 수·0주·1 이상인 분수·날짜는 '양 모름' (얼마나 팔지 고르는 버튼이 나간다)
    assert parse_sell("AAPL 0.5주 매도") == ("AAPL", None, None)
    assert parse_sell("제주항공 1.5주 매도") == ("제주항공", None, None)
    assert parse_sell("제주항공 0주 매도") == ("제주항공", None, None)
    assert parse_sell("제주항공 3/2 매도") == ("제주항공", None, None)
    assert parse_sell("12/25 제주항공 매도")[1:] == (None, None)
    assert parse_sell("제주항공 2/3 매도")[1] == 2 / 3 and parse_sell("제주항공 3분의 1 팔아줘")[1] == 1 / 3


def test_sell_words_that_are_not_orders_go_to_ask_1225():
    for q in ("오늘 매도한 거 뭐야", "매도 내역 보여줘", "제주항공 매도하지마", "제주항공 팔지 마", "제주항공 매도 취소",
              "주식 팔아야 하나", "제주항공 팔면 어떻게 돼", "어제 매도했어", "인버스 언제 매도해"):
        assert not is_sell_text(q), q
    for q in ("제주항공 절반 매도", "인버스 손절해", "제주항공 10주만 팔아", "sell AAPL 2주", "모두투어 매도", "팔자 제주항공"):
        assert is_sell_text(q), q


async def test_extra_button_needs_second_tap():
    t, calls = _tc()
    ran = []

    async def acc():
        ran.append("all")
        return "전부"

    async def half():
        ran.append("half")
        return "절반"

    async def dec():
        return "취소"
    pid = await t.propose("매도", acc, dec, "취소", extra=half, extra_label="절반 매도 (5주)")
    row = calls[-1][1]["reply_markup"]["inline_keyboard"][0]
    assert [b["text"] for b in row] == ["수락", "절반 매도 (5주)", "취소"]
    assert await t.handle_button(_cq(f"x:{pid}")) == "확인 대기" and ran == []
    assert await t.handle_button(_cq(f"y:{pid}")) == "확인 만료" and ran == []       # 절반을 눌렀는데 '정말 수락'은 무효
    assert await t.handle_button(_cq(f"x:{pid}")) == "확인 대기"
    assert await t.handle_button(_cq(f"z:{pid}")) == "절반" and ran == ["half"]


async def test_sell_text_goes_to_on_sell_and_falls_back_to_ask():
    t, calls = _tc()
    got, asked = [], []

    async def on_sell(text):
        got.append(text)
        return None if "없는" in text else ""

    async def on_ask(q, clear):
        asked.append(q)
        return {"ok": True, "answer": "답"}
    t.on_sell, t.on_ask = on_sell, on_ask
    t._started = 0
    msg = lambda s: {"chat": {"id": 777}, "text": s, "date": 10}      # noqa: E731
    assert await t.handle(msg("제주항공 절반 매도")) == "(매도 제안)" and got == ["제주항공 절반 매도"]
    assert await t.handle(msg("/sell 손오공 30%")) == "(매도 제안)" and got[-1] == "손오공 30%"
    assert await t.handle(msg("없는종목 매도")) == "(묻기)"
    assert await t.handle(msg("오늘 왜 장기투자 안 사?")) == "(묻기)" and len(got) == 3


async def test_runner_tg_sell_finds_holding_and_runs_exact_qty():
    import types
    import main
    sold, cmds = [], []

    class _My:
        rows = [{"symbol": "089590", "name": "제주항공", "qty": 1426, "avg": 9800.0, "last": 11000.0}]

        async def sell(self, sym, frac=1.0, qty=None):
            sold.append((sym, qty))
            return {"ok": True, "msg": f"제주항공 {qty}주 매도"}

    class _P:
        name, qty, avg_price, last_price = "KODEX 인버스", 100, 4000.0, 4100.0

    class _E:
        market = "KR"
        my = _My()
        pf = types.SimpleNamespace(positions={"114800": _P()})
        scanner = types.SimpleNamespace(name=lambda s: s)

        def last_price(self, s):
            return 4100.0

        async def command(self, cmd, arg=None):
            cmds.append((cmd, arg))
            return {"ok": True, "msg": "청산 주문"}
    t, calls = _tc()
    r = types.SimpleNamespace(engines={"KR": _E()}, _tg=t)
    r._tg_holdings = types.MethodType(main.Runner._tg_holdings, r)
    r._norm = main.Runner._norm
    sell = types.MethodType(main.Runner._tg_sell, r)
    assert await sell("제주항공 절반 매도") == ""
    pid = calls[-1][1]["reply_markup"]["inline_keyboard"][0][0]["callback_data"][2:]
    assert "713주" in calls[-1][1]["reply_markup"]["inline_keyboard"][0][0]["text"]
    await t.handle_button(_cq(f"a:{pid}"))
    await t.handle_button(_cq(f"y:{pid}"))
    assert sold == [("089590", 713)]
    assert await sell("인버스 매도") == ""                                   # 양을 안 정하면 전부·절반 버튼
    row = calls[-1][1]["reply_markup"]["inline_keyboard"][0]
    assert [b["text"] for b in row] == ["전부 매도 (100주)", "절반 매도 (50주)", "취소"]
    pid = row[1]["callback_data"][2:]
    await t.handle_button(_cq(f"x:{pid}"))
    await t.handle_button(_cq(f"z:{pid}"))
    assert cmds == [("close_part", {"symbol": "114800", "qty": 50})]
    assert "찾지 못했습니다" in await sell("에코프로 매도")


async def test_fill_notification_once_per_order_live_only():
    import types
    from engine import Engine
    from core.models import ExitReason, Purpose
    sent = []
    e = types.SimpleNamespace(mode="live", shadow=False, interactive=True, market="KR",
                              prof=types.SimpleNamespace(label="국내"), scanner=types.SimpleNamespace(name=lambda s: "제주항공"),
                              notifier=types.SimpleNamespace(fire=lambda k, t, th=0: sent.append((k, t))),
                              _inverse=lambda: set())
    o = types.SimpleNamespace(symbol="089590", filled_qty=122, avg_fill_price=10950.0, purpose=Purpose.ENTRY, exit_reason=None)
    Engine._notify_fill(e, o)
    assert sent[-1][0] == "FILL" and "매수 체결" in sent[-1][1] and "122주" in sent[-1][1]
    t = types.SimpleNamespace(entry_price=10950.0, exit_price=11380.0, net_pnl=50000.0)
    o2 = types.SimpleNamespace(symbol="089590", filled_qty=122, avg_fill_price=11380.0, purpose=Purpose.EXIT,
                               exit_reason=ExitReason.MANUAL)
    Engine._notify_fill(e, o2, t)
    assert "매도 체결" in sent[-1][1] and "+3.93%" in sent[-1][1]
    e.shadow = True
    Engine._notify_fill(e, o)
    assert len(sent) == 2                                                     # 페이퍼·후보는 알리지 않음


async def test_runner_tg_sell_matches_name_with_particles_or_extra_words_1225():
    """'제주항공을 절반 매도해줘' · '12/25 에 산 제주항공 매도': 조사나 다른 말이 붙어도 보유 종목을 찾는다.
    '내 주식 다 팔아'처럼 흔한 말만 있으면 아무 종목도 고르지 않고 보유 목록을 보여 준다."""
    import types
    import main

    class _My:
        rows = [{"symbol": "089590", "name": "제주항공", "qty": 1426, "avg": 9800.0, "last": 11000.0},
                {"symbol": "0000A0", "name": "ACE 미국주식베스트셀러", "qty": 3, "avg": 10000.0, "last": 10100.0}]

    class _E:
        market = "KR"
        my = _My()
        pf = types.SimpleNamespace(positions={})
        scanner = types.SimpleNamespace(name=lambda s: s)

        def last_price(self, s):
            return 0.0
    t, calls = _tc()
    r = types.SimpleNamespace(engines={"KR": _E()}, _tg=t)
    r._tg_holdings = types.MethodType(main.Runner._tg_holdings, r)
    r._norm = main.Runner._norm
    sell = types.MethodType(main.Runner._tg_sell, r)
    assert await sell("제주항공을 절반 매도해줘") == ""
    assert "제주항공" in calls[-1][1]["text"] and "713주" in calls[-1][1]["reply_markup"]["inline_keyboard"][0][0]["text"]
    n = len(calls)
    assert await sell("12/25 에 산 제주항공 매도") == "" and len(calls) == n + 1 and "제주항공" in calls[-1][1]["text"]
    row = calls[-1][1]["reply_markup"]["inline_keyboard"][0]
    assert any("전부 매도" in b["text"] for b in row) and any("절반 매도" in b["text"] for b in row)   # 양은 고르게
    n = len(calls)
    out = await sell("내 주식 다 팔아")
    assert "찾지 못했습니다" in out and "제주항공" in out and len(calls) == n            # 아무것도 제안하지 않음
    out = await sell("제주항공 0.5주 매도")                                             # 소수점 주 수 → 5주로 읽지 않고 고르게
    assert out == "" and not any("5주" in b["text"] and "713" not in b["text"] and "1426" not in b["text"]
                                for b in calls[-1][1]["reply_markup"]["inline_keyboard"][0])
