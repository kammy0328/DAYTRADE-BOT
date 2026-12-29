"""페이퍼(가상) 체결 브로커.

토스증권은 모의투자 환경이 없으므로, 실시간 시세(토스 WS 또는 데모 시세)를 받아 주문을 가상으로 체결한다.
TradingClient 인터페이스가 실계좌와 같아서 주문/리스크 로직을 그대로 검증할 수 있다.

체결 모델 2 (12-29)
- 접수 순간 바로 체결될 지정가면 '상대 호가'에 체결한다 (매수는 매도호가, 매도는 매수호가).
  실시간: 주문 직전에 받은 호가(note_book), 없으면 마지막 체결이 어느 쪽에서 났는지로 어림 (올라서 체결 = 매도호가 쪽)
  리플레이: 분봉에는 호가가 없으므로 마지막 가격에서 반 틱 불리하게 (사고파는 왕복에 한 틱 = 호가 차이 하나)
- 기다리는 지정가는 가격이 지나가도 '내 지정가'에 체결된다 (더 좋은 가격으로 쳐주지 않는다).
  같은 가격 거래는 대기열 순번을 알 수 없으므로 체결량의 절반만 인정
- 시장가: 현재가 ± 슬리피지 틱으로 전량 체결
- 부분 체결: 틱 거래량 × 참여율 만큼만 체결 → 부분체결/잔량처리 로직이 실제로 검증됨

예전 리플레이는 접수 순간 1주만 체결하고 나머지를 '다음 가격'에 채웠는데, 오르는 봉의 다음 가격은 그 1분의 최저가였다
(12-29 에 PC 분봉 13일로 비교: 인버스 28건 합계 +1.3% → 반 틱씩 불리하게 하면 -0.4%).
예전 모델(1)은 매도호가 1,282원에 낸 매수를 매수호가 1,281원에, 1,276원 매도를 다음 체결가 1,277원에 쳐줬다.
12-09~12-14 에 실거래와 가상 매매가 같은 신호로 산 13건: 실거래가 매수 평균 0.71틱 · 매도 0.27틱 불리, 건당 -0.078%p,
가상보다 나았던 건은 0건. 하루 여러 번 도는 인버스 ETF 에서는 이것이 수익의 큰 부분이었다.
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
from core.ticks import add_ticks, tick_size

FILL_MODEL = 2            # 가상 체결 계산 방식. 바뀌면 가상 성적(단계)·체결 보정 기록을 새로 센다
BOOK_FRESH_S = 3.0        # 주문 직전 호가를 이 시간까지만 믿는다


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
    crossing: bool = False   # 접수 순간 상대 호가에 닿아 일부 체결된 지정가 (나머지도 그때그때 상대 호가에 산다/판다)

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
        self._dir: dict[str, int] = {}          # 마지막으로 가격이 움직인 방향 (+1 = 매도호가 쪽 체결, -1 = 매수호가 쪽)
        self._vol: dict[str, float] = {}        # 마지막 틱 거래량 (리플레이: 접수 순간 얼마나 체결될 수 있나)
        self._books: dict[str, tuple] = {}      # 종목 → (매도호가, 매수호가, 받은 시각)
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
    def note_book(self, symbol: str, ask: float, bid: float) -> None:
        """주문 직전에 받은 최우선 호가 (주문 관리자가 알려 준다)."""
        if ask and bid and ask >= bid > 0:
            self._books[symbol] = (float(ask), float(bid), self.clock.now())

    def on_market_tick(self, t: Tick) -> None:
        prev = self.last.get(t.symbol)
        if prev is not None and t.price != prev:
            self._dir[t.symbol] = 1 if t.price > prev else -1
        self.last[t.symbol] = t.price
        self._vol[t.symbol] = t.volume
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
            else:                               # 기다리던 지정가: 지나가면 내 지정가에 체결
                lim = po.price or 0
                through = t.price < lim if po.side == Side.BUY else t.price > lim
                if po.crossing and (through or t.price == lim):
                    px, q = self._half_worse(t.price, lim, po), min(po.remaining, avail)
                elif through:
                    px, q = lim, (po.remaining if self.through_full else min(po.remaining, avail))
                elif t.price == lim:
                    px, q = lim, min(po.remaining, max(1, avail // 2))
            if px and q > 0:
                if po.order_type != OrderType.MARKET:
                    avail -= q
                self._fill(po, q, self._penalty(po, px))

    def _penalty(self, po: _PO, px: float) -> float:
        pen = int(getattr(self._risk, "fill_penalty_ticks", 0) or 0)
        return add_ticks(px, pen if po.side == Side.BUY else -pen, sec_of(po.symbol)) if pen else px

    @staticmethod
    def _half_worse(price: float, lim: float, po: _PO) -> float:
        """호가를 모를 때 상대 호가 어림: 마지막 가격에서 반 틱 불리하게 (지정가보다 나쁘게는 아님)."""
        half = tick_size(price, sec_of(po.symbol)) * 0.5
        return min(lim, price + half) if po.side == Side.BUY else max(lim, price - half)

    def _at_placement(self, po: _PO) -> None:
        """접수 순간: 시장가이거나 상대 호가에 닿는 지정가면 바로 체결."""
        sym = po.symbol
        last = self.last.get(sym)
        if last is None or sym in self.halted:
            return
        sec, buy, q = sec_of(sym), po.side == Side.BUY, po.remaining
        if po.order_type == OrderType.MARKET:
            px = add_ticks(last, self.slip if buy else -self.slip, sec)
        else:
            lim = po.price or 0
            bk = self._books.get(sym)
            if bk and (self.clock.now() - bk[2]).total_seconds() > BOOK_FRESH_S:
                bk = None
            if bk or self.through_full:
                d = self._dir.get(sym, 0)
                opp = (bk[0] if buy else bk[1]) if bk else \
                    (last if d == (1 if buy else -1) else add_ticks(last, 1 if buy else -1, sec))
                if (lim < opp) if buy else (lim > opp):
                    return                      # 상대 호가에 닿지 않음 → 기다린다
                px = opp
            else:                               # 리플레이: 호가를 모르므로 반 틱
                if (lim < last) if buy else (lim > last):
                    return
                px = self._half_worse(last, lim, po)
                q = min(q, max(1, int(self._vol.get(sym, 0.0) * self.participation)))
                po.crossing = True
        self._fill(po, q, self._penalty(po, px))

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
        self._at_placement(po)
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
        self._at_placement(npo)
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
