import asyncio
"""대기 자금 모으기: 하루 한 번, 1주가 될 때까지 이월, 산 주식은 봇이 건드리지 않음."""
from datetime import datetime, timedelta, timezone

import pytest

from core.clock import Phase
from core.models import Side
from tests.test_order_test import FakeToss, data_dir  # noqa: F401,F811

KST = timezone(timedelta(hours=9))


class Clk:
    def __init__(self, now):
        self._now, self._m = now, 0.0

    def now(self):
        return self._now

    def monotonic(self):
        self._m += 1.0
        return self._m


@pytest.fixture
def eng(settings, data_dir):  # noqa: F811
    from engine import Engine
    settings.mode = "demo"
    e = Engine(settings)
    e.mode = "live"
    e.trading = e.md = FakeToss()            # 매도호가 1,305원
    e.phase = Phase.TRADING
    e.risk.manual_pause = False
    e.risk.armed = True
    e.clock = Clk(datetime(2026, 12, 9, 10, 5, tzinfo=KST))
    e.s.risk.capital = 20_000                # 주문가능 10만원 중 단타 몫 2만원은 남겨 두고 나머지로 모으기
    yield e
    e.db.close()


async def test_off_by_default_places_nothing(eng):
    assert eng.saver is not None and not eng.saver.st["on"]
    await eng._saver_tick()
    assert eng.trading.placed == []


async def test_buys_once_a_day_and_keeps_shares_out_of_bot_book(eng):
    assert (await eng.command("save_config", {"on": True, "symbol": "114800", "amount": 3000}))["ok"]
    await eng._saver_tick()
    assert eng.trading.placed == [("114800", Side.BUY, 2, "MARKET")]          # 3,000원 → 1,305원 × 2주
    v = eng.saver.view()
    assert v["shares"] == 2 and abs(v["invested"] - (2 * 1305 + 0.2)) < 1e-6 and v["carry"] == pytest.approx(3000 - 2610.2)
    assert eng.pf.baseline["114800"] == 2 and not eng.pf.positions            # 봇 장부에는 없음 (팔지 않음)
    await eng._saver_tick()                                                    # 같은 날 다시 사지 않는다
    assert len(eng.trading.placed) == 1
    eng.clock._now += timedelta(days=1)
    await eng._saver_tick()                                                    # 다음 날: 이월 389.8 + 3,000 → 2주
    assert eng.trading.placed[-1] == ("114800", Side.BUY, 2, "MARKET") and eng.saver.view()["shares"] == 4


async def test_carries_over_until_one_share(eng):
    await eng.command("save_config", {"on": True, "symbol": "114800", "amount": 1000})
    await eng._saver_tick()
    assert eng.trading.placed == [] and eng.saver.view()["carry"] == 1000 and "모으는 중" in eng.saver.st["note"]
    eng.clock._now += timedelta(days=1)
    await eng._saver_tick()
    assert eng.trading.placed == [("114800", Side.BUY, 1, "MARKET")]


async def test_waits_when_paused_before_ten_or_not_armed(eng):
    await eng.command("save_config", {"on": True, "symbol": "114800", "amount": 3000})
    eng.risk.manual_pause = True
    await eng._saver_tick()
    assert eng.trading.placed == [] and eng.saver.st["done_day"] == ""          # 오늘 몫은 남겨 둔다
    eng.risk.manual_pause, eng.risk.armed = False, False
    await eng._saver_tick()
    assert eng.trading.placed == []
    eng.risk.armed = True
    eng.clock._now = eng.clock._now.replace(hour=9, minute=30)
    await eng._saver_tick()
    assert eng.trading.placed == []
    eng.clock._now = eng.clock._now.replace(hour=10, minute=1)
    await eng._saver_tick()
    assert len(eng.trading.placed) == 1 and eng.saver.view()["carry"] < 3000    # 기다린 동안 금액이 두 번 쌓이지 않음


async def test_config_validation_and_symbol_lock(eng):
    assert not (await eng.command("save_config", {"amount": 10}))["ok"]
    assert not (await eng.command("save_config", {"symbol": "12"}))["ok"]
    await eng.command("save_config", {"on": True, "symbol": "114800", "amount": 3000})
    await eng._saver_tick()
    r = await eng.command("save_config", {"symbol": "069500"})
    v = r["save"]
    assert r["ok"] and v["shares"] == 2                                         # 종목을 바꿔도 모은 주식은 그대로 남고
    assert [(i["symbol"], i["weight"]) for i in v["basket"]] == [("114800", 0.0), ("069500", 1.0)]   # 앞으로 살 몫만 바뀜
    assert (await eng.command("save_config", {"reset": True}))["ok"] and eng.saver.view()["shares"] == 0


async def test_paper_mode_is_virtual(eng):
    eng.mode = "paper"
    await eng.command("save_config", {"on": True, "symbol": "114800", "amount": 3000})
    await eng._saver_tick()
    assert eng.trading.placed == [] and eng.saver.view()["shares"] == 2 and "114800" not in eng.pf.baseline


def test_near_miss_recorded_and_signal_unchanged(settings):
    """조건 하나만 모자란 봉은 last_miss 로 알려 주고, 모든 조건이 맞으면 예전과 같은 신호를 낸다."""
    from datetime import datetime
    from core.models import Candle
    from strategy.momentum_breakout import MomentumBreakout

    class Ser:
        def __init__(self, bars):
            self.bars1, self.vwap, self.last_price = bars, 100.0, bars[-1].close

        def atr(self, n=14):
            return 1.0                                     # 1% (비용 바닥 약 0.46% 보다 큼)
    t = datetime(2026, 12, 8, 10, 0)
    settings.apply_market_defaults()
    st = MomentumBreakout(settings)
    base = [Candle("X", t, 1, 100.0, 100.5, 99.5, 100.2, 1000.0) for _ in range(5)]
    big = Candle("X", t, 1, 100.3, 101.0, 100.2, 100.9, 5000.0)       # 돌파 + 5배 + 양봉 + VWAP 위 0.9%
    sig = st.on_bar_close("X", big, Ser(base + [big]), t)
    assert sig is not None and st.last_miss is None and "5.0배" in sig.reason
    weak = Candle("X", t, 1, 100.3, 101.0, 100.2, 100.9, 2000.0)      # 거래량만 2배
    assert st.on_bar_close("X", weak, Ser(base + [weak]), t) is None
    assert st.last_miss["miss"] == "volume" and st.last_miss["vol_x"] == 2.0
    assert st.waiting_for("X", Ser(base + [weak])).startswith("돌파 대기")


async def test_basket_splits_daily_amount(eng):
    """바구니: 모은 돈을 한 통으로 보고 목표 비율보다 가장 모자란 종목부터 1주씩 (12-09)."""
    basket = [{"symbol": "114800", "weight": 2}, {"symbol": "069500", "weight": 1}]
    assert (await eng.command("save_config", {"on": True, "amount": 3000, "basket": basket}))["ok"]
    await eng._saver_tick()
    # 3,000원 통: 114800(목표 2,000원) 먼저 1주, 남은 돈으로 069500(목표 1,000원) 1주 — 둘 다 1,305원
    assert sorted(eng.trading.placed) == sorted([("114800", Side.BUY, 1, "MARKET"), ("069500", Side.BUY, 1, "MARKET")])
    v = eng.saver.view()
    assert v["shares"] == 2 and sum(i["carry"] for i in v["basket"]) < 400


def test_pooled_plan_waits_for_most_needed():
    from execution.saver import Saver

    class DB:
        def __init__(self): self.kv = {}
        def kv_get(self, k, d=None): return self.kv.get(k, d)
        def kv_set(self, k, v): self.kv[k] = v
    sv = Saver(DB())
    sv.set_basket([("069500", "KODEX 200", 1), ("360750", "TIGER 미국S&P500", 1), ("411060", "ACE KRX금현물", 1)])
    asks = {"069500": 82505, "360750": 23740, "411060": 22390}
    bought = []
    for day in range(1, 61):
        sv.fund(f"d{day}")
        for s, q in sv.pooled_plan(asks).items():
            sv.filled(f"d{day}", s, q, asks[s])
            bought.append((day, s))
    first = {s: next(d for d, x in bought if x == s) for s in asks}
    assert first["411060"] <= 4 and first["360750"] <= 7 and first["069500"] <= 20     # 예전(하루 1만원): 7·8·25일
    inv = {i["symbol"]: i["invested"] for i in sv.st["basket"]}
    tot = sum(inv.values())
    assert all(0.25 <= v / tot <= 0.42 for v in inv.values())                      # 비율은 1/3 근처


def test_legacy_single_symbol_migrates(settings):
    from execution.saver import Saver

    class DB:
        def __init__(self): self.v = {"symbol": "069500", "name": "KODEX 200", "shares": 3, "invested": 170000.0, "carry": 500.0,
                                      "px": 58000.0, "on": True, "amount": 10000, "buys": [["2026-12-01", 3, 56000.0]]}
        def kv_get(self, k): return self.v
        def kv_set(self, k, v): self.v = v
    sv = Saver(DB())
    v = sv.view()
    assert v["shares"] == 3 and v["basket"][0]["symbol"] == "069500" and v["basket"][0]["weight"] == 1.0
    assert v["buys"][0][3] == "069500" and "symbol" not in sv.st



async def test_keeps_day_trade_capital_untouched(eng):
    eng.save_config({"on": True, "amount": 10_000, "symbol": "069500"}) if not asyncio.iscoroutinefunction(eng.save_config) \
        else await eng.save_config({"on": True, "amount": 10_000, "symbol": "069500"})
    eng.s.risk.capital = 100_000               # 단타 운용 금액 = 주문가능 전부 → 모으기는 기다린다 (이월)
    await eng._saver_tick()
    assert eng.trading.placed == []
    assert "단타 운용 금액을 남겨 두려고" in eng.saver.view()["note"]


def test_auto_amount_rule():
    from execution.saver import MAX_AMOUNT, MIN_AMOUNT, auto_amount
    assert auto_amount(7_160_000, 0.10, 0) == 12_000                  # 71.6만원 ÷ 60거래일
    assert auto_amount(7_160_000, 0.10, 800_000) == MIN_AMOUNT        # 목표를 넘으면 최소 금액
    assert auto_amount(10_000_000_000, 0.5, 0) == MAX_AMOUNT


async def test_auto_flag_off_when_amount_changed(eng):
    await eng.command("save_config", {"on": True, "auto": True})
    assert eng.saver.view()["auto"] is True
    await eng.command("save_config", {"on": True, "amount": eng.saver.st["amount"]})      # 같은 금액 다시 저장 → 그대로
    assert eng.saver.view()["auto"] is True
    await eng.command("save_config", {"amount": 5000})
    assert eng.saver.view()["auto"] is False


def test_auto_saver_uses_three_way_basket_and_keeps_history():
    """12-09: '직접 정하기' 삭제 → 자동이면 지수·금 세 종목 똑같이. 이미 모은 종목 기록은 남긴다."""
    from execution.saver import PRESETS, Saver

    class DB:
        def __init__(self):
            self.kv = {}

        def kv_get(self, k, d=None):
            return self.kv.get(k, d)

        def kv_set(self, k, v):
            self.kv[k] = v
    sv = Saver(DB())
    sv.configure(symbol="069500", amount=20_000)
    sv.st["basket"][0]["shares"] = 3
    sv.configure(on=True, auto=True)
    act = {i["symbol"]: round(i["weight"], 4) for i in sv.st["basket"] if i["weight"] > 0}
    assert set(act) == set(PRESETS) and len(set(act.values())) == 1
    assert next(i for i in sv.st["basket"] if i["symbol"] == "069500")["shares"] == 3
    assert sv.st["on"] and not sv.ensure_auto_basket()          # 이미 세 종목이면 그대로


class _KV:
    def __init__(self, v=None):
        self.v = v

    def kv_get(self, k):
        return self.v

    def kv_set(self, k, v):
        self.v = v


def _today_state():
    return {"on": True, "amount": 5000, "funded_day": "2026-12-14", "done_day": "2026-12-14", "auto": True,
            "note": "2026-12-14 KODEX 200 모으는 중 (1주 80,320) · TIGER 미국S&P500 모으는 중 (1주 23,280)",
            "basket": [{"symbol": "069500", "name": "KODEX 200", "weight": 1 / 3, "carry": 6360.33, "shares": 0, "invested": 0.0, "px": 0.0},
                       {"symbol": "360750", "name": "TIGER 미국S&P500", "weight": 1 / 3, "carry": 15000.0, "shares": 0, "invested": 0.0, "px": 0.0},
                       {"symbol": "411060", "name": "ACE KRX금현물", "weight": 1 / 3, "carry": 1666.67, "shares": 1, "invested": 21973.0, "px": 22160.0}],
            "buys": [["2026-12-11", 1, 21970.0, "411060"]]}


def test_12_14_short_253won_buys_by_advancing_and_rechecks_today():
    from execution.saver import Saver
    sv = Saver(_KV(_today_state()))
    assert sv.st["done_day"] == "" and sv.st["funded_day"] == "2026-12-14"       # 오늘 다시 확인 (적립은 안 함)
    assert sv.due("2026-12-14", __import__("datetime").time(10, 30))
    want = sv.pooled_plan({"069500": 80320.0, "360750": 23280.0, "411060": 22150.0})
    assert want == {"360750": 1}                                               # 253원 모자라도 1주
    sv.filled("2026-12-14", "360750", 1, 23280.0, 3.5)
    pool = sum(i["carry"] for i in sv.st["basket"])
    assert -300 < pool < 0                                                      # 당겨 쓴 만큼 마이너스, 내일 적립에서 갚음
    assert sv.pooled_plan({"069500": 80320.0, "360750": 23280.0, "411060": 22150.0}) == {}
    again = Saver(_KV(sv.st))                                                  # 이미 산 날은 다시 확인하지 않음
    assert again.st["done_day"] == sv.st["done_day"]


def test_advance_only_when_short_by_10pct():
    from execution.saver import Saver
    st = _today_state()
    st["basket"][1]["carry"] = 15000 - 2500                                     # 모은 돈 20,527 → 2,753원 모자람 (11.8%)
    sv = Saver(_KV(st))
    assert sv.pooled_plan({"069500": 80320.0, "360750": 23280.0, "411060": 22150.0}) == {}


async def test_manual_amount_sticks_and_auto_brings_it_back(eng):
    """12-25: 하루 금액 직접 정하기를 되살림. 직접 정하면 고정되고, '자동'으로 되돌리면 그 자리에서 자동 금액으로 맞춘다."""
    await eng.command("save_config", {"on": True, "auto": True})
    r = await eng.command("save_config", {"amount": 5000, "manual": True})
    v = eng.saver.view()
    assert r["ok"] and v["amount"] == 5000 and v["manual"] is True and v["auto"] is False and eng.__dict__["_sv_month_at"] == 0.0
    assert not (await eng.command("save_config", {"manual": True}))["ok"]                    # 금액 없이 직접만은 안 됨
    assert not (await eng.command("save_config", {"amount": 500, "manual": True}))["ok"]    # 1,000원 미만
    assert eng.saver.view()["amount"] == 5000
    called = []
    eng.saver_auto_cb = lambda: called.append(1)
    r = await eng.command("save_config", {"auto": True})
    v = eng.saver.view()
    assert r["ok"] and v["auto"] is True and v["manual"] is False and called == [1]


def test_start_time_waits_an_hour_after_a_delayed_open():
    """새해 첫 거래일·수능일은 10시에 개장한다. 시각이 10시로 고정이면 개장 직후에 사게 된다 (12-25 점검)."""
    from datetime import time as _t
    from execution.saver import START, start_time
    assert start_time(None) == START == _t(10, 0)
    assert start_time(_t(9, 0)) == _t(10, 0)                # 평소
    assert start_time(_t(10, 0)) == _t(11, 0)               # 개장 1시간 늦춤 → 11시
    assert start_time(_t(8, 0)) == _t(10, 0)                # 일찍 열어도 10시보다 앞당기지는 않는다
    assert start_time(_t(23, 30)) == _t(23, 59)             # 이상한 값이 와도 시각 범위를 넘지 않는다


def test_due_respects_the_given_start(tmp_path):
    from datetime import time as _t
    from execution.saver import Saver
    from storage.logger_db import LoggerDB
    sv = Saver(LoggerDB(tmp_path / "s.sqlite3", "paper"))
    sv.configure(on=True, amount=5000)
    assert sv.active()
    assert sv.due("2027-01-04", _t(10, 30))                 # 기본(10시) 기준으로는 살 때
    assert not sv.due("2027-01-04", _t(10, 30), _t(11, 0))  # 10시 개장일: 11시 전에는 기다린다
    assert sv.due("2027-01-04", _t(11, 0), _t(11, 0))


def test_engine_saver_start_follows_todays_open():
    from datetime import time as _t
    from types import SimpleNamespace
    from engine import Engine
    e = SimpleNamespace(schedule=SimpleNamespace(open_t=_t(10, 0)))
    assert Engine._saver_start(e) == _t(11, 0)
    e.schedule.open_t = _t(9, 0)
    assert Engine._saver_start(e) == _t(10, 0)
    assert Engine._saver_start(SimpleNamespace()) == _t(10, 0)   # 시간표가 아직 없어도 기본값
