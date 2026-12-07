from datetime import timedelta

from core.clock import Phase
from core.models import EntrySignal, ExitReason
from execution.portfolio import Portfolio
from execution.risk_manager import RiskManager


def make(settings, clock):
    pf = Portfolio(settings)
    return pf, RiskManager(settings, pf, clock)


def open_pos(pf, clock, sym="A", qty=100, price=10_000, stop=9_880):
    p = pf.apply_entry_fill(sym, sym, qty, price, price * qty * 0.00015, clock.now(), stop)
    p.initial_stop = stop
    return p


# ---------------------------------------------------------------- 킬 스위치
def test_kill_switch_triggers_on_daily_loss_limit(settings, clock):
    pf, rm = make(settings, clock)
    settings.risk.daily_loss_limit = 0.025  # -250,000원
    pf.realized_today = -200_000
    p = open_pos(pf, clock, qty=100, price=10_000)
    p.last_price = 9_700  # 미실현 -30,000 - 비용
    assert not rm.check_kill_switch()
    assert not rm.kill.active
    p.last_price = 9_500  # 미실현 -50,000 - 비용 → 합계 -250,000 이하
    assert rm.check_kill_switch()
    assert rm.kill.active
    # 한 번만 발동
    assert not rm.check_kill_switch()
    # 발동 후 신규 진입 차단
    assert rm.entry_block("B", Phase.TRADING, False) == "킬 스위치"


def test_kill_state_roundtrip(settings, clock):
    pf, rm = make(settings, clock)
    rm.trigger_kill("테스트")
    rm.entries_today = {"A": 2}
    st = rm.to_state()
    pf2, rm2 = make(settings, clock)
    rm2.load_state(st)
    assert rm2.kill.active and rm2.kill.reason == "테스트"
    assert rm2.entries_today == {"A": 2}


# ---------------------------------------------------------------- 진입 제한
def test_entry_limits(settings, clock):
    pf, rm = make(settings, clock)
    settings.risk.max_positions = 1
    assert rm.entry_block("A", Phase.OPENING, False).startswith("진입 불가 시간")
    assert rm.entry_block("A", Phase.TRADING, False) == ""
    open_pos(pf, clock, "A")
    assert rm.entry_block("A", Phase.TRADING, False) == "이미 보유"
    assert "최대 보유" in rm.entry_block("B", Phase.TRADING, False)
    pf.positions.clear()
    rm.entries_today["B"] = settings.strategy.max_entries_per_symbol
    assert "소진" in rm.entry_block("B", Phase.TRADING, False)
    assert rm.entry_block("C", Phase.TRADING, True) == "진행 중 주문"


def test_consecutive_rejects_pause(settings, clock):
    pf, rm = make(settings, clock)
    settings.risk.max_consecutive_rejects = 3
    assert not rm.on_reject()
    assert not rm.on_reject()
    assert rm.on_reject()
    assert "연속" in rm.entry_block("A", Phase.TRADING, False)
    clock.advance(settings.risk.reject_pause_s + 1)
    assert rm.entry_block("A", Phase.TRADING, False) == ""


def test_position_sizing_respects_weight_and_risk(settings, clock):
    pf, rm = make(settings, clock)
    settings.risk.max_weight = 0.4
    settings.risk.max_order_krw = 5_000_000
    settings.risk.risk_per_trade = 0.005  # 50,000원
    q = rm.size(10_000, 9_800, buying_power=100_000_000)
    assert q == 250  # 50,000 / 200
    settings.risk.risk_per_trade = 0
    q2 = rm.size(10_000, 9_800, buying_power=100_000_000)
    assert q2 * 10_000 <= 4_000_000
    q3 = rm.size(10_000, 9_800, buying_power=1_000_000)
    assert q3 * 10_000 <= 1_000_000


def test_initial_stop_uses_tighter_of_fixed_and_swing(settings, clock):
    pf, rm = make(settings, clock)
    settings.risk.stop_loss_pct = 0.012
    settings.risk.min_stop_pct = 0.006
    sig = EntrySignal("A", 10_000, stop_hint=9_950, reason="t")
    # 스윙저점이 너무 가까우면 최소 손절폭 확보
    assert rm.initial_stop(sig, 10_000) == 9_940
    sig2 = EntrySignal("A", 10_000, stop_hint=9_900, reason="t")
    assert rm.initial_stop(sig2, 10_000) == 9_890
    sig3 = EntrySignal("A", 10_000, stop_hint=9_500, reason="t")
    assert rm.initial_stop(sig3, 10_000) == 9_880  # 고정 손절이 더 타이트


# ---------------------------------------------------------------- 손절·트레일링·타임컷
def test_stop_loss(settings, clock):
    pf, rm = make(settings, clock)
    p = open_pos(pf, clock, price=10_000, stop=9_880)
    assert rm.evaluate(p, 9_900, clock.now()) is None
    sig = rm.evaluate(p, 9_880, clock.now())
    assert sig and sig.reason == ExitReason.STOP_LOSS and sig.qty == 100


def test_trailing_stop_tracks_peak_and_exits(settings, clock):
    pf, rm = make(settings, clock)
    settings.risk.trail_activate_pct = 0.01
    settings.risk.trail_pct = 0.008
    settings.risk.take_profit_pct = 0.05
    settings.risk.breakeven_after_pct = 0.5  # 본전 스톱과 분리해서 검증
    p = open_pos(pf, clock, price=10_000, stop=9_880)
    assert rm.evaluate(p, 10_050, clock.now()) is None
    assert not p.trail_active
    assert rm.evaluate(p, 10_100, clock.now()) is None   # +1% → 트레일링 활성
    assert p.trail_active
    assert p.stop_price == 10_010                          # 10,100 * 0.992 = 10,019.2 → 호가 내림 10,010
    assert rm.evaluate(p, 10_300, clock.now()) is None    # 고점 갱신
    assert p.peak_price == 10_300
    assert p.stop_price == 10_210                          # 10,217.6 → 10원 호가 내림
    assert rm.evaluate(p, 10_220, clock.now()) is None
    sig = rm.evaluate(p, 10_210, clock.now())
    assert sig and sig.reason == ExitReason.TRAILING_STOP


def test_breakeven_moves_stop_up(settings, clock):
    pf, rm = make(settings, clock)
    settings.risk.breakeven_after_pct = 0.008
    settings.risk.trail_activate_pct = 0.05
    settings.risk.take_profit_pct = 0.05
    p = open_pos(pf, clock, price=10_000, stop=9_880)
    rm.evaluate(p, 10_080, clock.now())
    assert p.breakeven_set and p.stop_price >= 10_000
    sig = rm.evaluate(p, p.stop_price, clock.now())
    assert sig and sig.reason == ExitReason.TRAILING_STOP  # 초기 손절보다 높은 스톱 → 수익보전 청산


def test_take_profit_partial_then_trailing(settings, clock):
    pf, rm = make(settings, clock)
    settings.risk.take_profit_pct = 0.02
    settings.risk.partial_take_ratio = 0.5
    p = open_pos(pf, clock, price=10_000, stop=9_880)
    sig = rm.evaluate(p, 10_200, clock.now())
    assert sig and sig.reason == ExitReason.TAKE_PROFIT and sig.qty == 50
    assert p.partial_taken and p.trail_active
    # 다시 목표가를 넘어도 부분익절은 한 번만
    p.exiting = False
    assert rm.evaluate(p, 10_250, clock.now()) is None


def test_time_cut(settings, clock):
    pf, rm = make(settings, clock)
    settings.risk.time_cut_min = 4
    settings.risk.time_cut_min_progress = 0.003
    p = open_pos(pf, clock, price=10_000, stop=9_880)
    clock.advance(3 * 60)
    assert rm.evaluate(p, 10_010, clock.now()) is None
    clock.advance(61)
    sig = rm.evaluate(p, 10_010, clock.now())
    assert sig and sig.reason == ExitReason.TIME_CUT
    # 충분히 진전이 있으면 타임컷 아님
    p2 = open_pos(pf, clock, "B", price=10_000, stop=9_880)
    p2.entry_time = clock.now() - timedelta(minutes=5)
    assert rm.evaluate(p2, 10_040, clock.now()) is None


def test_exit_pnl_includes_costs(settings, clock):
    pf, rm = make(settings, clock)
    open_pos(pf, clock, price=10_000)
    net = pf.apply_exit_fill("x", "A", 100, 10_100, 10_100 * 100 * 0.00015, 10_100 * 100 * 0.002,
                             ExitReason.TAKE_PROFIT, clock.now())
    gross = 10_000
    costs = 10_000 * 100 * 0.00015 + 10_100 * 100 * (0.00015 + 0.002)
    assert abs(net - (gross - costs)) < 1e-6
    assert "A" not in pf.positions
    t = pf.finalize_exit("x", clock.now())
    assert t and t.qty == 100 and t.reason == ExitReason.TAKE_PROFIT
