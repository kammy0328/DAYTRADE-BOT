"""하락장 인버스 ETF: 보유 모드 청산 규칙, 진입 횟수, 국내 ETF 거래세 면제."""
from datetime import datetime

from config.settings import Settings
from core.clock import KST, Phase, SimClock
from core.models import ExitReason
from execution.portfolio import Portfolio
from execution.risk_manager import RiskManager

INV = "252670"


def rig():
    s = Settings()
    s.market = "KR"
    s.risk.commission_rate, s.risk.sell_tax_rate = 0.00015, 0.002
    s.regime.inverse_symbols, s.regime.inverse_mode = [INV], "hold"
    clock = SimClock(datetime(2026, 12, 7, 11, 0, tzinfo=KST), manual=True)
    pf = Portfolio(s)
    rm = RiskManager(s, pf, clock)
    rm.hold_symbols = {INV}
    return s, clock, pf, rm


def test_hold_has_no_time_cut_and_trails_by_atr():
    s, clock, pf, rm = rig()
    p = pf.apply_entry_fill(INV, "KODEX 200선물인버스2X", 100, 2000, 30, clock.now(), 1960)
    p.initial_stop = 1960
    clock.advance(30 * 60)                      # 단타 타임컷(4분)이 지나도
    assert rm.evaluate(p, 2001, clock.now(), atr=10) is None  # 보유 유지
    rm.evaluate(p, 2100, clock.now(), atr=10)                 # 고점 2100 → 스톱 2100 - 40 = 2060
    assert p.stop_price == 2060 and p.trail_active
    sig = rm.evaluate(p, 2055, clock.now(), atr=10)
    assert sig.reason == ExitReason.TRAILING_STOP and sig.qty == 100   # 부분 익절 없이 전량


def test_hold_entry_limit_uses_inverse_setting():
    s, clock, pf, rm = rig()
    s.strategy.max_entries_per_symbol = 1
    rm.entries_today = {INV: 1, "005930": 1}
    assert rm.entry_block("005930", Phase.TRADING, False).startswith("당일 진입")
    assert rm.entry_block(INV, Phase.TRADING, False) == ""       # 인버스는 하루 3회까지
    rm.entries_today[INV] = 3
    assert rm.entry_block(INV, Phase.TRADING, False).startswith("당일 진입 3회")


def test_kr_etf_has_no_sell_tax():
    s, clock, pf, rm = rig()
    s.risk.tax_exempt.add(INV)
    assert s.risk.tax_rate(INV) == 0.0
    assert s.risk.tax_rate("005930") == 0.002
    assert abs(pf.roundtrip_cost_pct(INV) - 0.0003) < 1e-12
    assert abs(pf.est_exit_cost(1000, 10, "005930") - 10000 * (0.00015 + 0.002)) < 1e-9
