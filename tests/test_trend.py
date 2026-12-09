"""중기 추세 (국내·미국): 월말 150일선 신호, 정수 주 맞춤, 가상 → 실거래 올리기·내리기, 실거래 주문."""
import asyncio
import math
from datetime import date, datetime, timedelta
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from execution import trend as T


def _days(n, start=date(2025, 1, 2)):
    out, d = [], start
    while len(out) < n:
        if d.weekday() < 5:
            out.append(d)
        d += timedelta(days=1)
    return out


def _bars(days, f):
    return [(d, f(i)) for i, d in enumerate(days)]


# ------------------------------------------------------------------ 신호
def test_signal_uses_last_month_end_close_not_today():
    days = _days(260)
    up = _bars(days, lambda i: 100 + i)                       # 계속 오름
    asof = date(2025, 12, 10)
    g = T.signal(up, asof)
    assert g["above"] and g["day"] < "2025-12-01"            # 지난달 마지막 거래일
    # 이번 달에 급락해도 이번 달 신호는 그대로 (월말 한 번만 봄)
    crash = [(d, c if d < date(2025, 12, 1) else 1.0) for d, c in up]
    assert T.signal(crash, asof)["above"]
    assert T.signal(up[:100], asof) is None                   # 150일이 안 되면 신호 없음


def test_targets_put_below_average_share_into_cash():
    days = _days(300)
    bars = {"102110": _bars(days, lambda i: 100 + i), "379800": _bars(days, lambda i: 400 - i),
            "379810": _bars(days, lambda i: 100 + i)}
    w, sig = T.targets("KR", bars, date(2026, 2, 10))
    assert w["102110"] == pytest.approx(1 / 3) and w["379800"] == 0 and w["357870"] == pytest.approx(1 / 3)
    assert sig["379800"]["above"] is False


def test_plan_orders_sells_first_and_skips_small_drift():
    w = {"A": 0.5, "B": 0.0, "C": 0.5}
    orders = T.plan_orders(w, 10_000, {"A": 40, "B": 10}, {"A": 100, "B": 100, "C": 100})
    assert orders[0] == ("B", "SELL", 10)                     # 판 돈으로 산다
    assert ("C", "BUY", 49) in orders
    assert ("A", "BUY", 9) in orders                          # A: 4,000 vs 5,000 → 10% 차이라 맞춤 (49주까지)
    # 3% 안쪽은 그대로
    assert T.plan_orders({"A": 1.0}, 10_000, {"A": 98}, {"A": 100}) == []


def test_simulate_matches_simple_case_and_costs_reduce_return():
    days = _days(600)
    up = _bars(days, lambda i: 100 * (1.001 ** i))
    down = _bars(days, lambda i: 100 * (0.999 ** i))
    ser = {"U": up, "D": down}
    a = T.simulate(ser, ["U", "D"], None, 0.0, 0.0)
    b = T.simulate(ser, ["U", "D"], None, 0.0, 0.01)
    assert sum(a["rule"]) > sum(a["hold"])                    # 내리는 쪽은 현금으로 피함
    assert sum(b["rule"]) < sum(a["rule"])
    assert len(a["rule"]) == len(a["days"]) == len(days) - 1


def test_validate_needs_long_history():
    days = _days(300)
    ser = {s: _bars(days, lambda i: 100 + i) for s in ("SPY", "QQQ", "EFA", "SHY")}
    v = T.validate("US", ser)
    assert v["ok"] is False and "부족" in v["why"]


# ------------------------------------------------------------------ 운영 (가짜 엔진)
class FakeTrading:
    def __init__(self, hold=None):
        self.orders, self.hold = [], dict(hold or {})

    async def get_holdings(self, market="KR"):
        return [SimpleNamespace(symbol=s, qty=q) for s, q in self.hold.items()]

    async def get_buying_power(self, market="KR"):
        return 10_000_000.0


class FakeEngine:
    def __init__(self, mode="live", now=datetime(2026, 1, 5, 10, 0)):
        self.mode = mode
        self.tz = ZoneInfo("Asia/Seoul")
        self._now = now.replace(tzinfo=self.tz)
        self.clock = SimpleNamespace(now=lambda: self._now)
        self.phase = SimpleNamespace(value="TRADING")
        self.md = SimpleNamespace()
        self.trading = FakeTrading()
        self.risk = SimpleNamespace(manual_pause=False, armed=True)
        self.logs = []
        self.notifier = SimpleNamespace(fire=lambda *a, **k: None)
        self.trades = []

    def last_price(self, s):
        return {"102110": 80_000.0, "379800": 20_000.0, "379810": 25_000.0, "357870": 58_000.0}.get(s)

    def log(self, lv, text, *a):
        self.logs.append(text)

    async def lane_trade(self, sym, side, qty, px, tag):
        self.trades.append((sym, side, qty))
        return qty, px, 0.0, ""


def _sleeves(tmp_path, eng, total=10_000_000.0, live=True):
    r = SimpleNamespace(engines={"KR": eng}, assets=SimpleNamespace(now_view={"total": total}),
                        _shared=SimpleNamespace(trading_enabled=live))
    tr = T.TrendSleeves(r, tmp_path)
    days = _days(320, date(2025, 1, 2))
    tr.bars = {"102110": _bars(days, lambda i: 100 + i), "379800": _bars(days, lambda i: 500 - i),
               "379810": _bars(days, lambda i: 100 + i), "357870": _bars(days, lambda i: 100.0)}

    async def no_refresh(m, force=False):
        return None
    tr.refresh = no_refresh
    return tr


def test_paper_starts_and_rebalances_once_per_month(tmp_path):
    eng = FakeEngine(mode="paper")
    tr = _sleeves(tmp_path, eng)
    asyncio.run(tr.tick())
    x = tr.book("KR")
    assert x["mode"] == "paper" and x["paper"]["started"] == "2026-01-05"
    assert x["paper"]["rebal"] == "2026-01"
    h = x["paper"]["holds"]
    assert h.get("102110") and h.get("379810") and h.get("357870") and not h.get("379800")   # 내림세는 현금 ETF 로
    cash_after = x["paper"]["cash"]
    asyncio.run(tr.tick())                                      # 같은 달엔 다시 안 맞춤
    assert x["paper"]["cash"] == cash_after
    assert tr.value("KR", "paper") == pytest.approx(1_000_000 * 0 + x["paper"]["cash"]
                                                     + sum(q * x["px"][s] for s, q in h.items()))


def test_outside_window_does_not_trade(tmp_path):
    eng = FakeEngine(mode="paper", now=datetime(2026, 1, 5, 9, 10))     # 09:30 전
    tr = _sleeves(tmp_path, eng)
    asyncio.run(tr.tick())
    assert tr.book("KR")["paper"]["rebal"] == ""


def test_promotion_needs_validation_live_main_and_five_days(tmp_path):
    eng = FakeEngine(mode="live")
    tr = _sleeves(tmp_path, eng)
    x = tr.book("KR")
    x["valid"] = {"ok": True, "why": "통과", "at": 1}
    asyncio.run(tr.tick())
    assert x["mode"] == "paper" and "0/5" in x["why"]
    x["paper"]["started"] = "2025-12-26"                       # 6거래일 전
    asyncio.run(tr.tick())
    assert x["mode"] == "live" and x["live"]["rebal"] == "2026-01"
    assert {s for s, side, q in eng.trades if side == "BUY"} == {"102110", "379810", "357870"}
    assert tr.reserve("KR") < tr.budget("KR")                  # 산 만큼은 몫에서 빠짐


def test_no_promotion_when_validation_fails_or_budget_small(tmp_path):
    eng = FakeEngine(mode="live")
    tr = _sleeves(tmp_path, eng, total=3_000_000)               # 10% = 30만원 < 최소 50만원
    x = tr.book("KR")
    x["paper"]["started"] = "2025-12-01"
    x["valid"] = {"ok": True, "why": "통과", "at": 1}
    asyncio.run(tr.tick())
    assert x["mode"] == "paper" and "1주 이상" in x["why"]
    x["valid"] = {"ok": False, "why": "검증 실패: 테스트", "at": 1}
    tr.r.assets.now_view["total"] = 50_000_000
    asyncio.run(tr.tick())
    assert x["mode"] == "paper" and "검증 실패" in x["why"]


def test_demote_keeps_real_holdings(tmp_path):
    eng = FakeEngine(mode="live")
    tr = _sleeves(tmp_path, eng)
    x = tr.book("KR")
    x.update(mode="live")
    x["live"].update(holds={"102110": 3}, rebal="2026-01")
    x["valid"] = {"ok": True, "why": "통과", "at": 1}
    tr.r._shared.trading_enabled = False                       # 메인 단타가 실거래가 아님
    asyncio.run(tr.tick())
    assert x["mode"] == "paper" and "팔지 않고" in x["why"] and x["live"]["holds"] == {"102110": 3}
    assert not eng.trades


def test_live_rebalance_never_sells_more_than_owned(tmp_path):
    eng = FakeEngine(mode="live")
    eng.trading.hold = {"379800": 2}                            # 기록은 10주지만 실제로는 2주 (직접 팜)
    tr = _sleeves(tmp_path, eng)
    x = tr.book("KR")
    x.update(mode="live")
    x["live"].update(holds={"379800": 10}, rebal="2025-12")
    x["valid"] = {"ok": True, "why": "통과", "at": 1}
    asyncio.run(tr.tick())
    sells = [(s, q) for s, side, q in eng.trades if side == "SELL"]
    assert sells == [("379800", 2)]


def test_short_data_retries_soon_and_full_history_uses_daily_url(tmp_path):
    """12-10: range=max 는 월봉이라 '일봉 부족'으로 실패했고, 실패한 검증도 일주일 뒤에야 다시 했다."""
    assert "period1=0" in T.YAHOO_ALL and "range" not in T.YAHOO_ALL
    tr = T.TrendSleeves(SimpleNamespace(engines={}), tmp_path)
    x = tr.book("US")
    x["valid"] = {"ok": False, "why": "검증할 일봉이 부족합니다", "at": 9e12}     # 예전 버전이 남긴 기록
    calls = []

    class Ses:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

    async def fake_proxy(ses, m):
        calls.append(m)
        days = _days(300)
        return {s: _bars(days, lambda i: 100 + i) for s in ("SPY", "QQQ", "EFA", "SHY")}

    async def fake_yahoo(ses, s, r):
        return []
    tr._proxy_series = fake_proxy
    tr._yahoo = fake_yahoo
    import aiohttp
    orig = aiohttp.ClientSession
    aiohttp.ClientSession = lambda **k: Ses()
    try:
        asyncio.run(tr.refresh("US"))
    finally:
        aiohttp.ClientSession = orig
    assert calls == ["US"]                                      # 'rule' 이 없으면 바로 다시 검증
    assert tr.book("US")["bad"] == 0                            # 자료 부족은 실패 횟수에 안 넣음


def test_min_live_covers_one_share_of_each_and_explains_budget(tmp_path):
    """12-10: 미국 몫 $541 · 최소 $600 이었지만 QQQM($267) 1/3 몫이 1주도 안 됐다 → 최소를 세 종목 1주씩으로."""
    eng = FakeEngine(mode="live")
    eng.s = SimpleNamespace(risk=SimpleNamespace(capital=810.19))
    r = SimpleNamespace(engines={"US": eng}, assets=SimpleNamespace(now_view={"total": 7_157_622}), _shared=None)
    tr = T.TrendSleeves(r, tmp_path)
    x = tr.book("US")
    x["px"] = {"SPYM": 85.25, "QQQM": 267.5, "IEFA": 94.5, "SHY": 81.2}
    assert tr.min_live("US") == pytest.approx(267.5 * 3 * 1.01)
    why = tr.short_why("US", 541.0)
    assert "$541" in why and "$811" in why and "$810" in why and "단타" in why
