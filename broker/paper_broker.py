"""페이퍼(가상) 체결 브로커.

토스증권은 모의투자 환경이 없으므로, 실시간 시세(토스 WS 또는 데모 시세)를 받아 주문을 가상으로 체결한다.
TradingClient 인터페이스가 실계좌와 같아서 주문/리스크 로직을 그대로 검증할 수 있다.

체결 모델 (보수적)
- 지정가 매수: 체결가가 지정가 '미만'으로 거래되거나, 접수 시점에 이미 시장가보다 높은 지정가(marketable)면 체결
  같은 가격 거래는 대기열 순번을 알 수 없으므로 체결량의 절반만 인정
- 시장가: 다음 틱 가격 ± 슬리피지 틱으로 전량 체결
- 부분 체결: 틱 거래량 × 참여율 만큼만 체결 → 부분체결/잔량처리 로직이 실제로 검증됨
- 수수료: 체결금액 × 수수료율, 매도 시 거래세
"""
from __future__ import annotations

import asyncio
import itertools
from dataclasses import dataclass
from datetime import datetime

from broker.base_client import BrokerError, Holding, TradingClient
from core.models import BrokerOrderUpdate, OrderType, Side, Tick
from core.market import sec_of
from core.ticks import add_ticks


@dataclass
class _PO:
    broker_id: str
    client_id: str
    symbol: str
    side: Side
    qty: int
    order_type: OrderType
    price: float | None
    status: str = "PENDING"
    filled: int = 0
    fill_amount: float = 0.0
    commission: float = 0.0
    tax: float = 0.0
    created: datetime | None = None
    fresh: bool = True  # 접수 직후 첫 틱 (marketable 판정)

    @property
    def remaining(self) -> int:
        return self.qty - self.filled

    @property
    def open(self) -> bool:
        return self.status in ("PENDING", "PARTIAL_FILLED")


@dataclass
class _Hold:
    qty: int = 0
    avg: float = 0.0
    name: str = ""


class PaperBroker(TradingClient):
    def __init__(self, settings, clock, cash: float | None = None, participation: float = 0.5, through_full: bool = False):
        self.s = settings
        self.clock = clock
        # 실시간 페이퍼: 내 지정가보다 '넘어선' 가격에 체결이 찍히면 (값·시간 우선이라) 내 주문은 이미 다 체결된 것.
        # 12-10: 미국 실시간 틱은 1~2주짜리 체결이 많아 SH 40주 매수가 1주씩만 차서 페이퍼·후보 비교가 틀어졌다.
        # 리플레이(분봉에서 만든 틱)는 예전 방식 그대로 (표 비교가 섞이지 않게)
        self.through_full = through_full
        self.cash = float(cash if cash is not None else settings.risk.capital)
        self.participation = participation
        self.commission_rate = settings.risk.commission_rate
        self.tax_rate = settings.risk.sell_tax_rate
        self.slip = settings.risk.slippage_ticks
        self._risk = settings.risk
        self.orders: dict[str, _PO] = {}
        self.holdings: dict[str, _Hold] = {}
        self.last: dict[str, float] = {}
        self.conditionals: dict[str, dict] = {}
        self.halted: set[str] = set()  # VI 등 단일가 (데모 시뮬레이션)
        self._ids = itertools.count(1)
        self.on_order_update = None
        self.on_conditional_update = None
        self.reject_next: list[str] = []  # 테스트용: 다음 주문 거부 코드

    # ------------------------------------------------------------------ 상태 저장/복원 (재시작 대비)
    def export_state(self) -> dict:
        return {"cash": self.cash, "holdings": {s: [h.qty, h.avg, h.name] for s, h in self.holdings.items() if h.qty > 0},
                "conditionals": [c for c in self.conditionals.values() if c["status"] == "WATCHING"]}

    def restore_state(self, st: dict | None) -> None:
        if not st:
            return
        self.cash = float(st.get("cash", self.cash))
        self.holdings = {s: _Hold(int(v[0]), float(v[1]), v[2] if len(v) > 2 else "") for s, v in
                         (st.get("holdings") or {}).items()}
        for c in st.get("conditionals") or []:
            self.conditionals[c["id"]] = c

    # ------------------------------------------------------------------ market feed
    def on_market_tick(self, t: Tick) -> None:
        self.last[t.symbol] = t.price
        if t.symbol in self.halted:
            return
        self._check_conditionals(t)
        avail = max(1, int(t.volume * self.participation))
        for po in list(self.orders.values()):
            if po.symbol != t.symbol or not po.open:
                continue
            if avail <= 0:
                break
            px = None
            q = 0
            if po.order_type == OrderType.MARKET:
                px = add_ticks(t.price, self.slip if po.side == Side.BUY else -self.slip, sec_of(t.symbol))
                q = po.remaining
            else:
                lim = po.price or 0
                if po.side == Side.BUY:
                    if self.through_full and t.price < lim:
                        px, q = min(lim, t.price), po.remaining
                    elif t.price < lim or (po.fresh and t.price <= lim):
                        px, q = min(lim, t.price), min(po.remaining, avail)
                    elif t.price == lim:
                        px, q = lim, min(po.remaining, max(1, avail // 2))
                else:
                    if self.through_full and t.price > lim:
                        px, q = max(lim, t.price), po.remaining
                    elif t.price > lim or (po.fresh and t.price >= lim):
                        px, q = max(lim, t.price), min(po.remaining, avail)
                    elif t.price == lim:
                        px, q = lim, min(po.remaining, max(1, avail // 2))
            po.fresh = False
            pen = int(getattr(self._risk, "fill_penalty_ticks", 0) or 0)
            if px and pen:
                px = add_ticks(px, pen if po.side == Side.BUY else -pen, sec_of(t.symbol))
            if px and q > 0:
                if po.order_type != OrderType.MARKET:
                    avail -= q
                self._fill(po, q, px)

    def _fill(self, po: _PO, q: int, px: float) -> None:
        amt = q * px
        comm = amt * self.commission_rate
        tax = amt * self._risk.tax_rate(po.symbol) if po.side == Side.SELL else 0.0
        h = self.holdings.setdefault(po.symbol, _Hold())
        if po.side == Side.BUY:
            self.cash -= amt + comm
            h.avg = (h.avg * h.qty + amt) / (h.qty + q)
            h.qty += q
        else:
            q = min(q, h.qty)
            if q <= 0:
                return
            self.cash += amt - comm - tax
            h.qty -= q
            if h.qty == 0:
                h.avg = 0.0
        po.filled += q
        po.fill_amount += amt
        po.commission += comm
        po.tax += tax
        po.status = "FILLED" if po.remaining == 0 else "PARTIAL_FILLED"
        self._emit(po, "FILL" if po.status == "FILLED" else "PARTIAL_FILL")

    def _snapshot(self, po: _PO, event: str = "") -> BrokerOrderUpdate:
        return BrokerOrderUpdate(
            broker_id=po.broker_id, symbol=po.symbol, side=po.side, status=po.status, quantity=po.qty,
            filled_qty=po.filled, avg_fill_price=(po.fill_amount / po.filled) if po.filled else None,
            commission=po.commission, tax=po.tax, event=event, client_id=po.client_id, price=po.price,
            order_type=po.order_type.value, ts=self.clock.now())

    def _emit(self, po: _PO, event: str) -> None:
        if self.on_order_update:
            snap = self._snapshot(po, event)
            try:
                asyncio.get_running_loop().call_soon(self.on_order_update, snap)
            except RuntimeError:
                self.on_order_update(snap)

    # ------------------------------------------------------------------ TradingClient
    async def place_order(self, client_id, symbol, side, qty, order_type, price) -> str:
        if self.reject_next:
            code = self.reject_next.pop(0)
            raise BrokerError(422, code, "paper reject")
        for po in self.orders.values():
            if po.client_id == client_id:
                return po.broker_id  # 멱등
            if po.symbol == symbol and po.open and po.side != side:
                raise BrokerError(409, "opposite-pending-order-exists", "반대 방향 대기 주문 존재")
        if qty <= 0:
            raise BrokerError(400, "invalid-request", "수량 오류")
        if side == Side.BUY:
            ref = price if order_type == OrderType.LIMIT else self.last.get(symbol, price or 0)
            reserved = sum((p.price or self.last.get(p.symbol, 0)) * p.remaining for p in self.orders.values()
                           if p.open and p.side == Side.BUY)
            if ref * qty * (1 + self.commission_rate) > self.cash - reserved:
                raise BrokerError(422, "insufficient-buying-power", "매수 가능 금액 부족")
        else:
            h = self.holdings.get(symbol)
            pending = sum(p.remaining for p in self.orders.values() if p.open and p.side == Side.SELL and p.symbol == symbol)
            if not h or h.qty - pending < qty:
                raise BrokerError(422, "insufficient-sellable-quantity", "매도 가능 수량 부족")
        bid = f"P{next(self._ids):08d}"
        po = _PO(bid, client_id, symbol, side, int(qty), order_type, price, created=self.clock.now())
        self.orders[bid] = po
        self._emit(po, "PENDING")
        if symbol in self.last and symbol not in self.halted:
            # 접수 즉시 현재가로 marketable 여부 판정
            self.on_market_tick(Tick(symbol, self.last[symbol], 0, self.clock.now()))
        return bid

    async def modify_order(self, broker_id, qty, order_type, price, symbol=None) -> str:
        po = self.orders.get(broker_id)
        if not po:
            raise BrokerError(404, "order-not-found")
        if po.status == "FILLED":
            raise BrokerError(409, "already-filled")
        if po.status == "CANCELED":
            raise BrokerError(409, "already-canceled")
        if po.status == "REPLACED":
            raise BrokerError(409, "already-modified")
        new_qty = min(int(qty), po.remaining)
        po.status = "REPLACED"
        self._emit(po, "REPLACED")
        bid = f"P{next(self._ids):08d}"
        npo = _PO(bid, po.client_id, po.symbol, po.side, new_qty, order_type,
                  price if order_type == OrderType.LIMIT else None, created=self.clock.now())
        self.orders[bid] = npo
        self._emit(npo, "PENDING")
        if po.symbol in self.last and po.symbol not in self.halted:
            self.on_market_tick(Tick(po.symbol, self.last[po.symbol], 0, self.clock.now()))
        return bid

    async def cancel_order(self, broker_id) -> None:
        po = self.orders.get(broker_id)
        if not po:
            raise BrokerError(404, "order-not-found")
        if po.status == "FILLED":
            raise BrokerError(409, "already-filled")
        if po.status in ("CANCELED", "REPLACED"):
            raise BrokerError(409, "already-canceled")
        po.status = "CANCELED"
        self._emit(po, "CANCELED")

    async def get_order(self, broker_id) -> BrokerOrderUpdate:
        po = self.orders.get(broker_id)
        if not po:
            raise BrokerError(404, "order-not-found")
        return self._snapshot(po)

    async def get_open_orders(self) -> list[BrokerOrderUpdate]:
        return [self._snapshot(p) for p in self.orders.values() if p.open]

    async def get_holdings(self, market: str = "KR") -> list[Holding]:
        return [Holding(s, h.name, h.qty, h.avg, self.last.get(s, h.avg)) for s, h in self.holdings.items() if h.qty > 0]

    async def get_buying_power(self, market: str = "KR") -> float:
        reserved = sum((p.price or self.last.get(p.symbol, 0)) * p.remaining for p in self.orders.values()
                       if p.open and p.side == Side.BUY)
        return max(0.0, self.cash - reserved)

    async def get_commission_rate(self, market: str = "KR") -> float | None:
        return self.commission_rate

    async def place_stop_conditional(self, client_id, symbol, qty, trigger, expire_date) -> str:
        cid = f"C{next(self._ids):06d}"
        self.conditionals[cid] = {"id": cid, "symbol": symbol, "qty": int(qty), "trigger": float(trigger),
                                  "client_id": client_id, "status": "WATCHING"}
        return cid

    async def cancel_conditional(self, cond_id) -> None:
        c = self.conditionals.get(cond_id)
        if not c or c["status"] != "WATCHING":
            raise BrokerError(404, "conditional-order-not-found")
        c["status"] = "CANCELED"

    async def list_open_conditionals(self) -> list[dict]:
        return [{"conditionalOrderId": c["id"], "symbol": c["symbol"], "quantity": str(c["qty"]),
                 "status": c["status"], "first": {"triggerPrice": str(c["trigger"])}}
                for c in self.conditionals.values() if c["status"] == "WATCHING"]

    def _check_conditionals(self, t: Tick) -> None:
        for c in list(self.conditionals.values()):
            if c["status"] != "WATCHING" or c["symbol"] != t.symbol or t.price > c["trigger"]:
                continue
            c["status"] = "ORDERED"
            h = self.holdings.get(t.symbol)
            q = min(c["qty"], h.qty if h else 0)
            bid = None
            if q > 0:
                bid = f"P{next(self._ids):08d}"
                po = _PO(bid, None, t.symbol, Side.SELL, q, OrderType.MARKET, None, created=self.clock.now())
                self.orders[bid] = po
            if self.on_conditional_update:
                self.on_conditional_update({"event": "ORDERED", "conditionalOrder": {
                    "conditionalOrderId": c["id"], "symbol": t.symbol, "status": "ORDERED",
                    "first": {"triggeredOrderId": bid}}})
            if bid:
                self._emit(self.orders[bid], "PENDING")
