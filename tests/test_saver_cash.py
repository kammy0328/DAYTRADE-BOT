"""12-23: 장기 모으기 사기 전(장 열리기 전이라도) 계좌 돈이 모자라면 얼마를 넣어야 하는지 텔레그램·앱으로 알린다."""
import types
from datetime import datetime

from broker.toss_client import TossClient
from engine import Engine
from execution.saver import Saver
from tests.test_order_test import data_dir  # noqa: F401
from tests.test_saver import _KV, _today_state


def _eng(now, bp, locked=True, capital=300_000.0):
    st = _today_state()
    st.update({"funded_day": "2026-12-23", "done_day": "", "rule_v": 2})
    sv = Saver(_KV(st))
    sent, logs = [], []
    tc = object.__new__(TossClient)

    async def gbp(market="KR"):
        return bp
    tc.get_buying_power = gbp
    prices = {"069500": 80320.0, "360750": 23280.0, "411060": 22150.0}

    async def price(sym):
        return None                                   # 장 밖: 호가 없음 → 전 거래일 종가

    async def daily(sym, n):
        return [{"c": prices[sym]}]
    e = types.SimpleNamespace(saver=sv, mode="live", shadow=False, trading=tc, market="KR", CASH_CHECK_FROM=Engine.CASH_CHECK_FROM,
                              clock=types.SimpleNamespace(now=lambda: now, monotonic=lambda: 1000.0),
                              schedule=types.SimpleNamespace(holiday=False), md=types.SimpleNamespace(get_daily_candles=daily),
                              s=types.SimpleNamespace(risk=types.SimpleNamespace(capital_max=False)),
                              risk=types.SimpleNamespace(capital=capital), pf=types.SimpleNamespace(positions={}),
                              live_locked=lambda: locked, log=lambda lv, m, cat=None: logs.append(m),
                              notifier=types.SimpleNamespace(fire=lambda k, m, t=0: sent.append((k, m))))
    e._saver_price = price
    for n in ("_saver_ask", "_saver_cash_alert", "_saver_reserve", "_saver_month", "_saver_month_check", "_saver_pending",
              "_calendar_today"):
        setattr(e, n, getattr(Engine, n).__get__(e))
    e._saver_start, e._weekdays_left = Engine._saver_start, Engine._weekdays_left
    return e, sv, sent


async def test_morning_before_open_short_cash_tells_deposit_once():
    e, sv, sent = _eng(datetime(2026, 12, 23, 8, 0), bp=5_000.0)
    await Engine._saver_cash_check(e)
    assert len(sent) == 1 and sent[0][0] == "SAVE_CASH"
    msg = sent[0][1]
    assert "TIGER 미국S&P500 1주" in msg and "19,000원 입금" in msg            # 23,280×1.01 − 5,000 → 천 원 올림
    assert sv.view()["cash"]["deposit"] == 19000
    e.__dict__["_sv_cash_at"] = 0
    await Engine._saver_cash_check(e)
    assert len(sent) == 1                                                       # 같은 금액은 다시 안 알림


async def test_enough_cash_or_outside_window_no_alert():
    e, sv, sent = _eng(datetime(2026, 12, 23, 8, 0), bp=100_000.0)
    await Engine._saver_cash_check(e)
    assert sent == [] and sv.view()["cash"] is None
    e, sv, sent = _eng(datetime(2026, 12, 23, 6, 0), bp=0.0)                      # 07:30 전
    await Engine._saver_cash_check(e)
    e, sv, sent2 = _eng(datetime(2026, 12, 26, 8, 0), bp=0.0)                     # 토요일
    await Engine._saver_cash_check(e)
    assert sent == [] and sent2 == []


async def test_unlocked_keeps_day_trade_reserve_in_the_math():
    e, sv, sent = _eng(datetime(2026, 12, 23, 9, 0), bp=100_000.0, locked=False, capital=300_000.0)
    await Engine._saver_cash_check(e)
    assert sent and "단타 운용 몫" in sent[0][1] and "224,000원 입금" in sent[0][1]


async def test_month_plan_counts_only_what_will_really_be_bought():
    """12-25: 이번 달 계획은 '모은 돈 + 남은 날 × 하루 금액'이 아니라 실제로 사게 될 것만 센다."""
    e, sv, sent = _eng(datetime(2026, 12, 23, 12, 0), bp=5_000.0)
    await Engine._saver_cash_check(e)                      # 10시 뒤라 하루 안내는 없고, 이번 달 계획만 계산
    mp = sv.view()["month"]
    # 12-23 은 오늘 몫을 넣었고 아직 차례가 남음(장중) → 남은 거래일 23, 24, 28, 29, 30 (25 성탄절 · 31 연말 휴장은 뺌)
    assert mp["days"] == 5 and sent == []
    # 손으로 따라가 본 값: 모은 돈 23,027원으로 오늘 S&P 1주(조금 모자란 몫은 당겨 삼) → 남은 4일은 하루 5,000원씩 모아도
    # 다음으로 모자란 KODEX 200(1주 8만원대)의 반 주에도 못 미쳐 사지 않는다 → 이번 달에 실제로 드는 돈은 S&P 1주 값뿐
    # (예전 계산은 23,027 + 6일 × 5,000 = 53,027원이 필요하다고 했다)
    assert [b["what"] for b in mp["buys"]] == ["TIGER 미국S&P500 1주"]
    assert mp["buys"][0]["in"] == 0 and mp["buys"][0]["date"] == "2026-12-23"
    assert mp["need"] == round(23280 * 1.01) and mp["deposit"] == 19000        # 아침 입금 안내(19,000원)와 같은 금액
    assert "더 넣으면 됩니다" in mp["text"] and mp["next"]["what"] == "TIGER 미국S&P500 1주"


async def test_small_daily_amount_says_no_turn_this_month_and_when_next():
    """사용자 PC 12-24: 하루 1,000원 · 모은 돈 754원인데 '5,000원 입금' 안내 → 이번 달엔 살 차례가 없다고 말하고 다음 매수를 알려 준다."""
    e, sv, sent = _eng(datetime(2026, 12, 24, 12, 0), bp=0.0)
    sv.st.update({"amount": 1000, "funded_day": "2026-12-24", "done_day": "2026-12-24"})
    for it, (carry, sh, inv) in zip(sv.st["basket"], ((251.0, 0, 0.0), (251.0, 1, 24475.0), (252.0, 1, 21710.0))):
        it.update(carry=carry, shares=sh, invested=inv)
    await Engine._saver_cash_check(e)
    mp = sv.view()["month"]
    assert mp["days"] == 3 and mp["need"] == 0 and mp["deposit"] == 0 and mp["buys"] == []      # 28, 29, 30
    assert mp["next"] and mp["next"]["in"] > 30 and "이번 달에는 살 차례가 없습니다" in mp["text"] and "다음 매수는 약" in mp["text"]
    assert sv.st["basket"][0]["carry"] == 251.0 and sv.st["done_day"] == "2026-12-24"        # 미리 돌려 봐도 상태는 그대로


async def test_first_trading_day_of_month_message_skips_new_year_holiday():
    e, sv, sent = _eng(datetime(2027, 1, 1, 8, 0), bp=0.0)   # 1월 1일은 휴장 → 안내 없음
    sv.st["funded_day"] = "2026-12-30"
    await Engine._saver_cash_check(e)
    assert not any("1월 계획" in m for _, m in sent)
    e, sv, sent = _eng(datetime(2027, 1, 4, 8, 0), bp=0.0)   # 첫 거래일(월) 아침 → 텔레그램 한 번
    sv.st["funded_day"] = "2026-12-30"
    await Engine._saver_cash_check(e)
    assert len([m for _, m in sent if "1월 계획" in m]) == 1
    e.__dict__["_sv_month_at"] = 0
    await Engine._saver_cash_check(e)
    assert len([m for _, m in sent if "1월 계획" in m]) == 1


async def test_holiday_morning_asks_calendar_first_and_stays_quiet():
    """캘린더는 08:40 에 받는데 안내는 07:30 부터: 휴장일 아침에 어제 값으로 입금하라고 하지 않게 그날 처음에 한 번 받는다."""
    calls = []

    async def cal(market="KR"):
        calls.append(market)
        return None                                           # 정규장 없음 = 휴장
    e, sv, sent = _eng(datetime(2026, 12, 23, 8, 0), bp=0.0)
    e.md.get_market_calendar = cal
    e.schedule = types.SimpleNamespace(holiday=False, apply_calendar=lambda c: setattr(e.schedule, "holiday", not c))
    e.__dict__["_cal_day"] = "2026-12-22"
    await Engine._saver_cash_check(e)
    e.__dict__["_sv_cash_at"] = 0
    await Engine._saver_cash_check(e)
    assert calls == ["KR"] and e.schedule.holiday and not [m for k, m in sent if "입금해 주세요" in m]


async def test_short_cash_keeps_todays_turn_open_and_buys_after_deposit(settings, data_dir):  # noqa: F811
    """12-25: 돈이 모자라 못 사면 그날 차례를 끝내 버려, 입금해도 다음 거래일까지 사지 않았다 → 5분마다 다시 보고 입금되면 삼."""
    from datetime import timedelta, timezone
    from core.clock import Phase
    from core.models import Side
    from tests.test_order_test import FakeToss
    from tests.test_saver import Clk
    settings.mode = "demo"
    e = Engine(settings)
    try:
        e.mode = "live"
        e.trading = e.md = FakeToss()                          # 매도호가 1,305원
        e.phase = Phase.TRADING
        e.risk.manual_pause, e.risk.armed = False, True
        e.clock = Clk(datetime(2026, 12, 9, 10, 5, tzinfo=timezone(timedelta(hours=9))))
        e.s.risk.capital = 0
        bp = {"v": 500.0}

        async def gbp(market="KR"):
            return bp["v"]
        e.trading.get_buying_power = gbp
        sent = []
        e.notifier = types.SimpleNamespace(fire=lambda k, m, t=0: sent.append((k, m)), enabled=True)
        assert (await e.command("save_config", {"on": True, "symbol": "114800", "amount": 3000}))["ok"]
        await e._saver_tick()
        v = e.saver.view()
        assert e.trading.placed == [] and v["done_day"] != "2026-12-09" and "계좌 돈이 모자라 기다림" in v["note"]
        assert len(sent) == 1 and "지금 KODEX 인버스 2주" in sent[0][1] and "입금되면 오늘 장중에" in sent[0][1]
        await e._saver_tick()                                  # 5분이 안 지남 → 다시 보지 않음
        assert len(sent) == 1 and e.trading.placed == []
        e.__dict__["_sv_retry_at"] = 0
        await e._saver_tick()                                  # 아직 돈 없음: 같은 금액이면 다시 알리지 않음, 오늘 몫도 다시 넣지 않음
        assert len(sent) == 1 and e.saver.view()["carry"] == 3000
        bp["v"] = 50_000.0                                     # 입금
        e.__dict__["_sv_retry_at"] = 0
        await e._saver_tick()
        v = e.saver.view()
        assert e.trading.placed == [("114800", Side.BUY, 2, "MARKET")] and v["done_day"] == "2026-12-09" and v["cash"] is None
    finally:
        e.db.close()


def test_same_day_deposit_alert_does_not_flap_on_rounding_edge():
    """5분마다 다시 볼 때 호가가 조금 움직여 올림 경계를 넘나들어도 알림은 한 번. 계좌 돈이 바뀌면 남은 금액을 다시 알린다."""
    e, sv, sent = _eng(datetime(2026, 12, 23, 10, 30), bp=5_000.0)
    alert = Engine._saver_cash_alert.__get__(e)
    alert("2026-12-23", 23_990.0, 5_000.0, 0.0, "TIGER 미국S&P500 1주", when="지금")       # 18,990 → 19,000원
    alert("2026-12-23", 24_010.0, 5_000.0, 0.0, "TIGER 미국S&P500 1주", when="지금")       # 19,010 → 20,000원: 다시 알리지 않음
    alert("2026-12-23", 23_990.0, 5_000.0, 0.0, "TIGER 미국S&P500 1주", when="지금")
    assert len(sent) == 1 and sv.view()["cash"]["deposit"] == 19000 and sv.view()["cash"]["told"] == 19000
    alert("2026-12-23", 23_990.0, 15_000.0, 0.0, "TIGER 미국S&P500 1주", when="지금")      # 1만 원만 입금 → 남은 9,000원을 알림
    assert len(sent) == 2 and "9,000원 입금" in sent[1][1]
    alert("2026-12-23", 27_500.0, 15_000.0, 0.0, "TIGER 미국S&P500 1주", when="지금")      # 필요한 돈이 눈에 띄게 늘면 다시
    assert len(sent) == 3
    alert("2026-12-24", 23_990.0, 15_000.0, 0.0, "TIGER 미국S&P500 1주")                   # 다음 날은 새로
    assert len(sent) == 4

