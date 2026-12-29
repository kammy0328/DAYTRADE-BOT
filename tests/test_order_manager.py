import asyncio

import pytest

from broker.paper_broker import PaperBroker
from core.models import EntrySignal, ExitReason, OrderState, OrderType, Tick
from execution.order_manager import OrderManager
from execution.portfolio import Portfolio
from execution.risk_manager import RiskManager


async def drain(n: int = 8):
    for _ in range(n):
        await asyncio.sleep(0)


class Rig:
    def __init__(self, settings, clock):
        self.s, self.clock = settings, clock
        self.paper = PaperBroker(settings, clock, cash=50_000_000)
        self.pf = Portfolio(settings)
        self.risk = RiskManager(settings, self.pf, clock)
        self.last = {}
        self.om = OrderManager(settings, self.paper, self.pf, self.risk, clock, last_price=self.last.get)
        self.paper.on_order_update = self.om.on_broker_update

    def tick(self, sym, price, vol=1000):
        self.last[sym] = price
        self.paper.on_market_tick(Tick(sym, price, vol, self.clock.now()))

    async def open(self, sym="A", qty=100, price=10_000):
        self.tick(sym, price, 0)
        o = await self.om.submit_entry(EntrySignal(sym, price, None, "t"), qty, price * 0.988)
        await drain()
        self.tick(sym, price - 10, 10_000)  # 지정가 아래로 거래 → 전량 체결
        await drain()
        return o


@pytest.fixture
def rig(settings, clock):
    settings.execution.reprice_after_s = 1.5
    settings.execution.max_reprices = 2
    settings.execution.entry_cancel_after_s = 6.0
    settings.execution.order_poll_s = 999
    return Rig(settings, clock)


async def test_entry_partial_fill_then_cancel_remainder(rig):
    rig.tick("A", 10_000, 0)
    o = await rig.om.submit_entry(EntrySignal("A", 10_000, None, "t"), 100, 9_880)
    await drain()
    assert o.order_type == OrderType.LIMIT and o.price == 10_010
    assert o.state == OrderState.PARTIALLY_FILLED and o.filled_qty == 1   # 접수 즉시 1주 체결 (참여율 모델)
    assert rig.pf.positions["A"].qty == 1
    # 가격이 위로 도망가서 더 이상 체결되지 않음
    rig.tick("A", 10_100, 50)
    await drain()
    rig.clock.advance(7)
    await rig.om.manage()
    await drain()
    assert o.state == OrderState.CANCELED
    assert o.filled_qty == 1 and o.remaining == 99
    assert rig.om.active_order("A") is None
    assert rig.pf.positions["A"].qty == 1          # 부분 체결분은 포지션으로 남는다
    assert rig.risk.entries_today["A"] == 1


async def test_exit_limit_unfilled_reprices_then_converts_to_market(rig):
    await rig.open("A", 100, 10_000)
    assert rig.pf.positions["A"].qty == 100
    rig.paper.halted.add("A")             # 접수 즉시 체결을 막고
    o = await rig.om.submit_exit("A", 100, ExitReason.TIME_CUT)
    rig.paper.halted.discard("A")
    await drain()
    assert o.order_type == OrderType.LIMIT and o.state == OrderState.OPEN
    first_id = o.broker_id
    # 매도 지정가보다 낮은 가격에서만 거래 → 미체결
    for k in range(2):
        rig.clock.advance(1.6)
        rig.last["A"] = 9_900
        rig.paper.last["A"] = 9_800     # 실제 시세는 이미 정정 가격(9,900 아래 한두 틱)보다 낮다 → 정정해도 바로 체결되지 않음
        await rig.om.manage()
        await drain()
        rig.tick("A", 9_800, 100)   # 정정 가격보다 낮아 여전히 미체결
        await drain()
    assert o.reprice_count == 2 and o.order_type == OrderType.LIMIT
    assert o.broker_id != first_id and len(o.broker_ids_history) == 3   # 정정마다 새 orderId
    rig.clock.advance(1.6)
    await rig.om.manage()      # 최대 정정 횟수 초과 → 시장가 전환
    await drain()
    assert o.market_converted
    await drain()
    if o.state != OrderState.FILLED:
        rig.tick("A", 9_790, 100)
        await drain()
    assert o.state == OrderState.FILLED
    assert "A" not in rig.pf.positions
    assert rig.pf.trades[-1].reason == ExitReason.TIME_CUT
    assert rig.pf.trades[-1].qty == 100


async def test_urgent_exit_goes_market_immediately(rig):
    await rig.open("A", 50, 10_000)
    o = await rig.om.submit_exit("A", 50, ExitReason.STOP_LOSS)
    await drain()
    assert o.order_type == OrderType.MARKET
    assert o.state == OrderState.FILLED
    assert rig.pf.trades[-1].reason == ExitReason.STOP_LOSS


async def test_exit_cancels_pending_entry_first(rig):
    rig.tick("A", 10_000, 0)
    e = await rig.om.submit_entry(EntrySignal("A", 10_000, None, "t"), 100, 9_880)
    await drain()
    assert e.filled_qty == 1 and e.active
    x = await rig.om.submit_exit("A", 100, ExitReason.KILL_SWITCH)
    await drain()
    assert e.state == OrderState.CANCELED
    assert x is not None and x.qty == 1   # 실제 보유분만 청산
    assert x.state == OrderState.FILLED
    assert "A" not in rig.pf.positions


async def test_duplicate_entry_blocked(rig):
    rig.tick("A", 10_000, 0)
    rig.paper.halted.add("A")
    o1 = await rig.om.submit_entry(EntrySignal("A", 10_000, None, "t"), 10, 9_880)
    o2 = await rig.om.submit_entry(EntrySignal("A", 10_000, None, "t"), 10, 9_880)
    assert o1 is not None and o2 is None


async def test_rejects_count_and_pause(rig, settings):
    settings.risk.max_consecutive_rejects = 2
    rig.tick("A", 10_000, 0)
    rig.paper.reject_next = ["stock-restricted", "stock-restricted"]
    o1 = await rig.om.submit_entry(EntrySignal("A", 10_000, None, "t"), 10, 9_880)
    assert o1.state == OrderState.REJECTED
    o2 = await rig.om.submit_entry(EntrySignal("A", 10_000, None, "t"), 10, 9_880)
    assert o2.state == OrderState.REJECTED
    assert rig.risk.paused_until is not None


async def test_fill_deltas_not_double_counted(rig):
    """같은 체결 이벤트가 WS 와 폴링으로 두 번 들어와도 한 번만 반영."""
    await rig.open("A", 100, 10_000)
    o = next(iter(rig.om.orders.values()))
    snap = await rig.paper.get_order(o.broker_id)
    rig.om.on_broker_update(snap)
    rig.om.on_broker_update(snap)
    assert rig.pf.positions["A"].qty == 100


async def test_conditional_trigger_registers_catastrophe_exit(rig):
    await rig.open("A", 100, 10_000)
    rig.paper.on_conditional_update = lambda d: rig.om.attach_conditional_trigger(
        d["conditionalOrder"]["first"]["triggeredOrderId"], d["conditionalOrder"]["symbol"])
    await rig.paper.place_stop_conditional("cs-1", "A", 100, 9_700, "2026-12-08")
    rig.tick("A", 9_690, 10)
    await drain()
    rig.tick("A", 9_680, 10)
    await drain()
    assert "A" not in rig.pf.positions
    assert rig.pf.trades[-1].reason == ExitReason.CATASTROPHE


class TossLikeUS(PaperBroker):
    """토스 규칙 흉내: 미국 주식은 시장가로 정정할 수 없다 (가격 정정만)."""

    async def modify_order(self, broker_id, qty, order_type, price, symbol=None):
        from broker.base_client import BrokerError
        from core.market import market_of
        if symbol and market_of(symbol) == "US" and order_type != OrderType.LIMIT:
            raise BrokerError(400, "modify-restricted", "us")
        return await super().modify_order(broker_id, qty, order_type, price, symbol)


async def test_us_exit_market_switch_cancels_then_sends_new_market_order(settings, clock):
    settings.execution.reprice_after_s = 1.5
    settings.execution.max_reprices = 1
    settings.execution.order_poll_s = 999
    r = Rig(settings, clock)
    r.paper = TossLikeUS(settings, clock, cash=50_000_000)
    from core.market import sec_of
    r.om = OrderManager(settings, r.paper, r.pf, r.risk, clock, last_price=r.last.get, sec_type=sec_of)
    r.paper.on_order_update = r.om.on_broker_update
    await r.open("RBLX", 10, 64.0)
    assert r.pf.positions["RBLX"].qty == 10
    r.paper.halted.add("RBLX")
    o = await r.om.submit_exit("RBLX", 10, ExitReason.TIME_CUT)      # 지정가로 먼저 내는 청산 (손절은 처음부터 시장가)
    r.paper.halted.discard("RBLX")
    await drain()
    for _ in range(3):                      # 가격 정정 1번 → 그래도 안 팔리면 시장가 전환(= 취소 후 새 시장가)
        clock.advance(1.6)
        r.last["RBLX"] = 63.0
        await r.om.manage()
        await drain()
        r.tick("RBLX", 62.5, 100)
        await drain()
    if o.state != OrderState.FILLED:
        r.tick("RBLX", 62.4, 100)
        await drain()
    assert o.state == OrderState.FILLED and "RBLX" not in r.pf.positions, (o.state, o.reprice_count, o.broker_ids_history)
    assert o.market_converted and o.order_type == OrderType.MARKET
