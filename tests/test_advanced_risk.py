"""보강지시서 5장 체크리스트: 분할 익절·본절 고정·타임컷·눌림 재돌파."""
from datetime import datetime, timedelta

from config.settings import Settings
from core.clock import KST, SimClock
from core.models import ExitReason, Tick
from execution.portfolio import Portfolio
from execution.risk_manager import RiskManager
from market_data.candle_builder import CandleBuilder
from strategy.pullback import PullbackRebreak


def rig():
    s = Settings()
    s.strategy.name = "pullback"
    s.apply_strategy_preset()
    # 보강지시서 원안 값으로 검증 (프리셋은 검증 결과에 따라 1.5R·30%·타임컷 없음으로 바뀜)
    s.risk.first_tp_r, s.risk.first_tp_sell_ratio, s.risk.initial_time_cut_sec = 0.0, 0.5, 240.0
    s.risk.commission_rate, s.risk.sell_tax_rate = 0.00015, 0.002
    clock = SimClock(datetime(2026, 12, 7, 9, 30, tzinfo=KST), manual=True)
    pf = Portfolio(s)
    return s, clock, pf, RiskManager(s, pf, clock)


def open_pos(pf, clock, qty=100, price=10_000, stop=9_880):
    p = pf.apply_entry_fill("005930", "가", qty, price, price * qty * 0.00015, clock.now(), stop)
    p.initial_stop = stop
    return p


def test_first_target_sells_half_and_locks_breakeven():
    s, clock, pf, rm = rig()
    p = open_pos(pf, clock)
    assert rm.evaluate(p, 10_100, clock.now()) is None and p.stage == "INITIAL"
    sig = rm.evaluate(p, 10_150, clock.now())                # +1.5%
    assert sig.reason == ExitReason.TAKE_PROFIT and sig.qty == 50
    assert p.stage == "TRAILING" and p.stop_price == 10_030   # 진입가 +0.25% (호가 올림)
    assert rm.evaluate(p, 10_200, clock.now()) is None or p.exiting  # 중복 익절 트리거 없음


def test_return_to_entry_exits_at_breakeven_with_positive_total():
    s, clock, pf, rm = rig()
    p = open_pos(pf, clock)
    rm.evaluate(p, 10_150, clock.now())
    pf.apply_exit_fill("tp", "005930", 50, 10_150, 10_150 * 50 * 0.00015, 10_150 * 50 * 0.002,
                       ExitReason.TAKE_PROFIT, clock.now())
    sig = rm.evaluate(p, 10_030, clock.now())
    assert sig.reason == ExitReason.TRAILING_STOP and sig.qty == 50
    pf.apply_exit_fill("be", "005930", 50, 10_030, 10_030 * 50 * 0.00015, 10_030 * 50 * 0.002,
                       ExitReason.TRAILING_STOP, clock.now())
    assert "005930" not in pf.positions and pf.realized_today > 0


def test_single_share_skips_partial_but_locks_breakeven():
    s, clock, pf, rm = rig()
    p = open_pos(pf, clock, qty=1)
    assert rm.evaluate(p, 10_150, clock.now()) is None
    assert p.stage == "TRAILING" and p.stop_price >= 10_030


def test_initial_time_cut_and_disabled_after_partial():
    s, clock, pf, rm = rig()
    p = open_pos(pf, clock)
    clock.advance(239)
    assert rm.evaluate(p, 10_020, clock.now()) is None
    clock.advance(2)
    assert rm.evaluate(p, 10_020, clock.now()).reason == ExitReason.TIME_CUT
    s2, clock2, pf2, rm2 = rig()
    q = open_pos(pf2, clock2)
    rm2.evaluate(q, 10_150, clock2.now())
    q.exiting = False
    clock2.advance(600)
    assert rm2.evaluate(q, 10_120, clock2.now()) is None      # TRAILING 상태: 타임컷 없음


def test_atr_trailing_offset_uses_larger_of_pct_and_atr():
    s, clock, pf, rm = rig()
    p = open_pos(pf, clock)
    rm.evaluate(p, 10_150, clock.now())
    p.exiting = False
    rm.evaluate(p, 10_500, clock.now(), atr=100)              # 오프셋 = max(84, 150) = 150
    assert p.stop_price == 10_350


def T(m, s=0):
    return datetime(2026, 12, 7, 9, 0, tzinfo=KST) + timedelta(minutes=m, seconds=s)


def test_pullback_rebreak_pattern_fires():
    s = Settings()
    s.strategy.name = "pullback"
    s.apply_strategy_preset()
    s.strategy.trading_windows = []
    s.strategy.require_ema_trend = False
    strat = PullbackRebreak(s)
    cb = CandleBuilder()
    sig = []
    cb.on_close.append(lambda sym, c: sig.append(strat.on_bar_close(sym, c, cb.series[sym], c.start + timedelta(minutes=1))))
    # (시가, 고가, 저가, 종가, 거래량): 시초 5분 박스 → 돌파 → 눌림(VWAP 근처) → 거래량 동반 재돌파
    bars = [(100, 101, 99.5, 100.5, 100)] * 5 + [(100.5, 101, 100, 100.8, 100)] * 5 + [
        (100.8, 102.0, 100.8, 101.9, 300),   # 돌파
        (101.9, 102.1, 101.0, 101.2, 80),    # 눌림 시작
        (101.2, 101.3, 100.7, 100.9, 60),    # 눌림 (VWAP 근처)
        (100.9, 101.6, 100.9, 101.5, 400),   # 눌림 고가(101.3) 재돌파, 거래량 급증, 상단 마감
    ]
    for i, (o, h, l, c, v) in enumerate(bars):
        for k, px in enumerate((o, l, h, c)):
            cb.on_tick(Tick("A", px, v / 4, T(i, 1 + 14 * k)))
    cb.on_timer(T(len(bars), 3))
    fired = [x for x in sig if x is not None]
    assert len(fired) == 1 and fired[0].stop_hint == 100.7
