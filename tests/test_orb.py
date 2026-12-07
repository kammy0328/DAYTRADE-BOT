from datetime import datetime, timedelta

from config.settings import Settings
from core.clock import KST
from core.models import EntrySignal, Tick
from execution.portfolio import Portfolio
from execution.risk_manager import RiskManager
from market_data.candle_builder import CandleBuilder
from strategy.orb import OpeningRangeBreakout


def T(h, m, s=0):
    return datetime(2026, 12, 7, h, m, s, tzinfo=KST)


def feed(cb, sym, bars):
    for i, (o, h, l, c) in enumerate(bars):
        t0 = T(9, 0) + timedelta(minutes=i)
        for k, p in enumerate((o, l, h, c) if c >= o else (o, h, l, c)):
            cb.on_tick(Tick(sym, p, 100, t0 + timedelta(seconds=1 + 14 * k)))
    cb.on_timer(T(9, len(bars), 3))


def test_orb_arms_on_bullish_range_and_fires_once():
    s = Settings()
    strat = OpeningRangeBreakout(s)
    cb = CandleBuilder()
    feed(cb, "A", [(100, 101, 99.5, 100.5), (100.5, 101.5, 100, 101), (101, 102, 100.8, 101.8),
                   (101.8, 102.2, 101.2, 101.5), (101.5, 102.0, 101.0, 101.9)])
    ser = cb.get("A")
    ser.daily_atr = 5.0
    now = T(9, 5, 3)
    assert strat.on_tick("A", 102.0, ser, now) is None          # 고가(102.2) 미돌파
    assert ser.or_state == "armed" and ser.or_high == 102.2 and ser.or_low == 99.5
    sig = strat.on_tick("A", 102.3, ser, now)
    assert isinstance(sig, EntrySignal) and sig.atr == 5.0
    assert strat.on_tick("A", 102.6, ser, now) is None          # 하루 1회


def test_orb_skips_bearish_range():
    s = Settings()
    strat = OpeningRangeBreakout(s)
    cb = CandleBuilder()
    feed(cb, "B", [(100, 100.5, 99, 99.5), (99.5, 99.8, 98.5, 99), (99, 99.4, 98, 98.5),
                   (98.5, 99, 98, 98.8), (98.8, 99.2, 98.2, 98.9)])
    ser = cb.get("B")
    assert strat.on_tick("B", 101, ser, T(9, 5, 3)) is None
    assert ser.or_state == "skip"


def test_orb_stop_uses_daily_atr_fraction():
    s = Settings()
    s.risk.stop_mode = "orb"
    s.risk.orb_atr_frac = 0.1
    s.risk.min_stop_pct = 0.003
    rm = RiskManager(s, Portfolio(s), None)
    sig = EntrySignal("005930", 100_000, stop_hint=98_000, reason="t", atr=5_000)
    assert rm.initial_stop(sig, 100_000) == 99_500        # 100,000 - 0.1×5,000
    sig2 = EntrySignal("005930", 100_000, stop_hint=98_000, reason="t", atr=None)
    assert rm.initial_stop(sig2, 100_000) == 98_000       # ATR 없으면 시초 구간 저가
