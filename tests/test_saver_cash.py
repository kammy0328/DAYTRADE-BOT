"""12-23: 장기 모으기 사기 전(장 열리기 전이라도) 계좌 돈이 모자라면 얼마를 넣어야 하는지 텔레그램·앱으로 알린다."""
import types
from datetime import datetime

from broker.toss_client import TossClient
from engine import Engine
from execution.saver import Saver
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
    for n in ("_saver_ask", "_saver_cash_alert", "_saver_reserve", "_saver_month", "_saver_month_check"):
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


async def test_month_plan_and_first_trading_day_message():
    e, sv, sent = _eng(datetime(2026, 12, 23, 12, 0), bp=50_000.0)
    await Engine._saver_cash_check(e)                      # 10시 뒤라 하루 안내는 없고, 이번 달 계획만 계산
    mp = sv.view()["month"]
    # 12-23(오늘 적립함) 뒤 남은 평일: 24, 25, 28, 29, 30, 31 → 6일 × 5,000 + 모은 돈 23,027
    assert mp["days"] == 6 and mp["need"] == 53027 and mp["deposit"] == 4000 and sent == []
    e, sv, sent = _eng(datetime(2027, 1, 1, 8, 0), bp=0.0)   # 1월 첫 평일 아침 → 텔레그램 한 번
    sv.st["funded_day"] = "2026-12-31"
    await Engine._saver_cash_check(e)
    assert any("1월 입금 계획" in m for _, m in sent)
    n = len(sent)
    e.__dict__["_sv_month_at"] = 0
    await Engine._saver_cash_check(e)
    assert len([m for _, m in sent if "입금 계획" in m]) == 1 and len(sent) >= n
