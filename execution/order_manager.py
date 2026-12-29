"""주문 상태 머신.

PENDING_SUBMIT → OPEN → PARTIALLY_FILLED → FILLED / CANCELED / REJECTED

- 진입: 지정가(현재가 + N틱). reprice_after_s 마다 최대 max_reprices 회 정정, entry_cancel_after_s 지나면 잔량 취소(추격 안 함)
- 청산: 긴급(손절·킬·장마감·수동)은 즉시 시장가. 그 외 지정가 → 정정 → 그래도 남으면 시장가 전환
- 정정 시 토스는 새 orderId 를 발급(REPLACED) → 하나의 내부 주문(client_id)이 여러 broker_id 를 가질 수 있음
- 같은 종목 동시 주문 1개 (반대 방향 대기주문 존재 시 409 방지)
- 체결 반영은 broker_id 별 누적 체결량 차분(delta)으로 계산해 중복 반영을 막는다
"""
from __future__ import annotations

import asyncio
import logging
from collections import defaultdict
from datetime import datetime
from typing import Callable

from broker.base_client import BrokerError, TradingClient
from core.models import (BROKER_STATUS_MAP, BrokerOrderUpdate, EntrySignal, ExitReason, Order, OrderState,
                         OrderType, Purpose, Side, new_client_id)
from core.market import fmt_money, fmt_px, market_of
from core.repeat_log import first_warn
from core.ticks import add_ticks, tick_size
from core.tasks import spawn
from execution.portfolio import Portfolio
from execution.risk_manager import RiskManager

log = logging.getLogger("orders")


class _Fills:
    __slots__ = ("qty", "amount", "commission", "tax", "est_comm", "est_tax")

    def __init__(self):
        self.qty = 0.0
        self.amount = 0.0
        self.commission = 0.0
        self.tax = 0.0
        self.est_comm = 0.0                       # 증권사가 수수료를 0 으로 보내 와서 우리가 추정해 넣은 몫
        self.est_tax = 0.0


ODD_TICKS = 3        # 판단 가격보다 이만큼(틱) 이상 불리하고
ODD_BPS = 30         # 0.3% 이상이면 이상 체결 알림 (실거래만)
STALL_S = 90         # 부분 체결 뒤 이만큼(초) 잔량이 안 채워지면 알림


class OrderManager:
    def __init__(self, settings, broker: TradingClient, portfolio: Portfolio, risk: RiskManager, clock,
                 db=None, events=None, last_price: Callable[[str], float | None] | None = None,
                 sec_type: Callable[[str], str] | None = None, name_of: Callable[[str], str] | None = None):
        self.s = settings
        self.ex = settings.execution
        self.broker = broker
        self.pf = portfolio
        self.risk = risk
        self.clock = clock
        self.db = db
        self.events = events
        self.last_price = last_price or (lambda s: None)
        self.sec_type = sec_type or (lambda s: "STOCK")
        self.name_of = name_of or (lambda s: s)
        self.orders: dict[str, Order] = {}
        self.by_broker: dict[str, str] = {}
        self.active_by_symbol: dict[str, str] = {}
        self._fills: dict[str, _Fills] = defaultdict(_Fills)
        self._unknown: dict[str, BrokerOrderUpdate] = {}
        self._locks: dict[str, asyncio.Lock] = defaultdict(asyncio.Lock)
        self._last_update: dict[str, datetime] = {}
        self._stop_for: dict[str, float] = {}       # client_id -> 진입 시 계산한 손절가
        self._signal_px: dict[str, float] = {}
        self._exit_ref: dict[str, float] = {}       # 청산 결정 순간 가격 (슬리피지 측정용)
        self.on_slippage = None                     # (purpose, ticks, bps) → 엔진이 하루 통계로 모음
        self.get_book = None                        # async (symbol) -> {"ask","bid"} | None (실시간 모드만)
        self.journal = None                         # 연구 일지 (storage/journal.py)
        self.spread_skips = 0
        # 체결 품질: 체결이 나쁜 시간대(현지 30분 단위)는 진입 조건을 좁힌다 (엔진이 실거래 기록으로 정함)
        self.strict_buckets: set[str] = set()
        self.estimate_costs = False        # 실거래(토스): 체결 알림의 수수료·세금이 0 이면 요율로 추정
        self.protect_until = None          # 개장 직후 체결 보호가 끝나는 시각 (엔진이 개장 때 정함)
        self.odd_alert = False            # 실거래만: 이상 체결·부분 체결 정체 알림
        self._last_fill_at: dict[str, object] = {}
        self._odd_sent: set[str] = set()
        self.on_position_closed = None              # callback(symbol)
        self.on_entry_filled = None                 # callback(symbol, position)
        self.on_exit_filled = None                  # callback(symbol)
        self.on_alert = None                        # callback(kind, msg)
        self.on_fill = None                         # callback(symbol, purpose, price, qty): 실거래·페이퍼 체결 실시간 비교용
        self.on_order_done = None                   # callback(order, trade|None): 체결이 있던 주문이 끝나면 (텔레그램 체결 알림)

    # ------------------------------------------------------------------ 조회
    def active_order(self, symbol: str) -> Order | None:
        cid = self.active_by_symbol.get(symbol)
        o = self.orders.get(cid) if cid else None
        return o if o and o.active else None

    def active_orders(self) -> list[Order]:
        return [o for o in self.orders.values() if o.active]

    def _log(self, level: str, msg: str, cat: str = "order") -> None:
        now = self.clock.now()
        if getattr(self, "quiet", False):         # 리플레이 엔진: 앱 로그(bot.log)에 가짜 체결처럼 남기지 않는다
            log.debug(msg)
        else:
            getattr(log, "warning" if level == "warn" else level if level in ("info", "error") else "info")(msg)
        if self.db:
            self.db.log_event(now, level, cat, msg)
        if self.events:
            self.events.publish("log", {"ts": now.isoformat(), "level": level, "cat": cat, "msg": msg})

    def _persist(self, o: Order, action: str, detail=None) -> None:
        now = self.clock.now()
        if self.db:
            self.db.upsert_order(o, now)
            self.db.log_order_action(now, o.client_id, o.broker_id, action, detail)
        if self.events:
            self.events.publish("order", o.to_dict())

    # ------------------------------------------------------------------ 진입
    def protecting(self) -> bool:
        """개장 직후 체결 보호 중인지 (호가가 얇고 튀는 때)."""
        return self.protect_until is not None and self.clock.now() < self.protect_until

    async def submit_entry(self, sig: EntrySignal, qty: int, stop: float) -> Order | None:
        sym = sig.symbol
        async with self._locks[sym]:
            if self.active_order(sym) or sym in self.pf.positions or self.risk.locked():
                return None
            last = self.last_price(sym) or sig.price
            price = add_ticks(last, self.s.strategy.entry_offset_ticks, self.sec_type(sym))
            book = await self._book(sym)
            guard = self.protecting()
            if guard and not book and self.ex.use_orderbook:
                self._j("skip", s=sym, why="open_protect_nobook", sig=sig.price, last=last)
                self._log("info", f"{self.name_of(sym)} 개장 직후라 호가를 확인하지 못하면 진입하지 않습니다")
                return None
            if book:
                ask, bid = book["ask"], book["bid"]
                mid = (ask + bid) / 2
                now_l = self.clock.now()
                strict = f"{now_l.hour:02d}:{0 if now_l.minute < 30 else 30:02d}" in self.strict_buckets or guard
                max_spread = self.ex.max_spread_pct * (0.5 if strict else 1.0)
                if mid > 0 and (ask - bid) / mid > max_spread:
                    self.spread_skips += 1
                    self._j("skip", s=sym, why="spread", ask=ask, bid=bid, sig=sig.price, last=last)
                    self._log("info", f"{self.name_of(sym)} 호가 차이 {(ask - bid) / mid * 100:.2f}% 로 넓어 진입 안 함"
                              + (" (개장 직후 체결 보호로 기준을 절반으로)" if guard else " (체결이 나쁜 시간대라 기준을 절반으로)" if strict else ""))
                    return None
                cap = sig.price * (1 + self.s.strategy.max_vwap_extension / (6 if strict else 3))
                if ask > cap:
                    self._j("skip", s=sym, why="ask_above_cap", ask=ask, bid=bid, sig=sig.price, cap=cap)
                    self._log("info", f"{self.name_of(sym)} 매도호가 {fmt_px(sym, ask)} 가 신호가보다 너무 높아 진입 안 함")
                    return None
                price = ask                             # 최우선 매도호가 지정가 (바로 체결, 추가 틱 안 냄)
                note = getattr(self.broker, "note_book", None)
                if callable(note):                      # 가상 체결은 이 호가에 맞춰 체결시킨다 (실거래 브로커에는 없음)
                    note(sym, ask, bid)
            o = Order(new_client_id("en"), sym, Side.BUY, qty, OrderType.LIMIT, float(price), Purpose.ENTRY,
                      self.clock.now())
            self._register(o)
            self._stop_for[o.client_id] = stop
            self._signal_px[o.client_id] = sig.price
            self._j("entry", s=sym, cid=o.client_id, px=o.price, sig=sig.price, last=last, qty=qty, stop=stop,
                    ask=book["ask"] if book else None, bid=book["bid"] if book else None, why=sig.reason)
            await self._place(o)
            return o

    # ------------------------------------------------------------------ 청산
    async def submit_exit(self, symbol: str, qty: int, reason: ExitReason) -> Order | None:
        async with self._locks[symbol]:
            pos = self.pf.positions.get(symbol)
            if pos is None or pos.qty <= 0:
                return None
            cur = self.active_order(symbol)
            if cur is not None:
                if cur.purpose == Purpose.EXIT:
                    # 이미 청산 중: 더 긴급한 사유면 시장가로 격상
                    if reason.urgent and cur.order_type != OrderType.MARKET:
                        cur.exit_reason = reason
                        await self._to_market(cur)
                    return cur
                # 진입 주문이 남아 있으면 먼저 취소 (반대방향 대기주문 409 방지)
                await self._cancel(cur, "청산 우선")
                for _ in range(30):
                    if not cur.active:
                        break
                    await asyncio.sleep(0.1)
                pos = self.pf.positions.get(symbol)
                if pos is None:
                    return None
            qty = min(qty, pos.qty)
            urgent = reason.urgent and self.ex.urgent_exit_market
            if urgent:
                otype, price = OrderType.MARKET, None
            else:
                last = self.last_price(symbol) or pos.last_price or pos.avg_price
                otype, price = OrderType.LIMIT, float(add_ticks(last, 0, self.sec_type(symbol)))
            o = Order(new_client_id("ex"), symbol, Side.SELL, qty, otype, price, Purpose.EXIT, self.clock.now(),
                      exit_reason=reason)
            self._exit_ref[o.client_id] = float(self.last_price(symbol) or pos.last_price or pos.avg_price)
            self._j("exit", s=symbol, cid=o.client_id, reason=reason.value, qty=qty, otype=otype.value, px=price,
                    ref=self._exit_ref[o.client_id], avg=pos.avg_price, peak=pos.peak_price, low=pos.low_price,
                    stop=pos.stop_price, stage=pos.stage, held_s=(self.clock.now() - pos.entry_time).total_seconds())
            pos.exiting = True
            self._register(o)
            await self._place(o)
            if o.state == OrderState.REJECTED:
                pos.exiting = False
            return o

    def _register(self, o: Order) -> None:
        self.orders[o.client_id] = o
        self.active_by_symbol[o.symbol] = o.client_id
        o.last_action_at = self.clock.now()

    async def _place(self, o: Order, client_id: str | None = None) -> None:
        cid = client_id or o.client_id
        self._persist(o, "SUBMIT", {"price": o.price, "type": o.order_type.value, "qty": o.remaining})
        try:
            bid = await self.broker.place_order(cid, o.symbol, o.side, o.remaining, o.order_type, o.price)
        except BrokerError as e:
            o.state = OrderState.REJECTED
            o.reject_reason = f"{e.code} {e.message}"
            self._release(o)
            paused = self.risk.on_reject() if e.is_reject or e.status == 0 else False
            self._persist(o, "REJECTED", {"code": e.code, "msg": e.message})
            self._log("warn", f"{self.name_of(o.symbol)} {('매수' if o.side == Side.BUY else '매도')} 주문 거부: {e.code}")
            if paused and self.on_alert:
                self.on_alert("REJECT_PAUSE", f"주문 거부가 연속 발생해 {self.s.risk.reject_pause_s}초간 신규 진입을 멈춥니다.")
            if o.purpose == Purpose.EXIT:
                pos = self.pf.positions.get(o.symbol)
                if pos:
                    pos.exiting = False
            return
        self.risk.on_accept()
        self._bind(o, bid)
        if o.state == OrderState.PENDING_SUBMIT:
            o.state = OrderState.OPEN
        o.last_action_at = self.clock.now()
        self._persist(o, "ACCEPTED", {"broker_id": bid})
        kind = "매수" if o.side == Side.BUY else "매도"
        px = "시장가" if o.order_type == OrderType.MARKET else fmt_px(o.symbol, o.price)
        why = "" if o.purpose == Purpose.ENTRY else f" · {o.exit_reason.value}"
        self._log("info", f"{self.name_of(o.symbol)} {kind} {o.remaining}주 {px}{why}")

    def _bind(self, o: Order, bid: str) -> None:
        o.broker_id = bid
        if bid not in o.broker_ids_history:
            o.broker_ids_history.append(bid)
        self.by_broker[bid] = o.client_id
        pending = self._unknown.pop(bid, None)
        if pending is not None:
            self.on_broker_update(pending)

    def _release(self, o: Order) -> None:
        if self.active_by_symbol.get(o.symbol) == o.client_id:
            del self.active_by_symbol[o.symbol]

    # ------------------------------------------------------------------ 정정/취소/시장가 전환
    async def _cancel(self, o: Order, why: str = "") -> None:
        if not o.broker_id or not o.active or o.cancel_requested:
            return
        o.cancel_requested = True
        try:
            await self.broker.cancel_order(o.broker_id)
            self._persist(o, "CANCEL_REQ", {"why": why})
        except BrokerError as e:
            if e.code in ("already-filled", "already-canceled", "already-rejected"):
                await self._refresh(o)
            else:
                o.cancel_requested = False
                self._log("warn", f"{self.name_of(o.symbol)} 취소 실패: {e.code}")

    async def _modify(self, o: Order, otype: OrderType, price: float | None) -> bool:
        if not o.broker_id or not o.active:
            return False
        old = o.broker_id
        try:
            nb = await self.broker.modify_order(old, o.remaining, otype, price, symbol=o.symbol)
        except BrokerError as e:
            if e.code in ("already-filled", "already-canceled", "already-modified", "already-rejected"):
                await self._refresh(o)
                return False
            if e.code in ("already-processing", "request-in-progress"):
                return False
            if e.code in ("modify-restricted",) and otype == OrderType.MARKET:
                # 정정이 막히면(미국 주식은 항상) 취소 후 시장가 신규 주문. 취소 확인이 바로 올 수 있으니 표시를 먼저 한다
                o.market_converted = True
                self._log("info", f"{self.name_of(o.symbol)} 시장가로 정정할 수 없어 취소 후 시장가로 다시 주문합니다")
                await self._cancel(o, "정정 제한 → 재주문")
                return False
            self._log("warn", f"{self.name_of(o.symbol)} 정정 실패: {e.code}")
            return False
        o.order_type = otype
        o.price = price
        o.reprice_count += 1
        o.last_action_at = self.clock.now()
        self._bind(o, nb)
        self._persist(o, "MODIFIED", {"old": old, "new": nb, "type": otype.value, "price": price})
        return True

    async def _to_market(self, o: Order) -> None:
        if o.order_type == OrderType.MARKET:
            return
        ok = await self._modify(o, OrderType.MARKET, None)
        if ok:
            o.market_converted = True
            self._log("info", f"{self.name_of(o.symbol)} 미체결 잔량 {o.remaining}주 시장가 전환")

    async def _refresh(self, o: Order) -> None:
        if not o.broker_id:
            return
        try:
            u = await self.broker.get_order(o.broker_id)
            self.on_broker_update(u)
        except BrokerError:
            pass

    @staticmethod
    def _est(real: float, est: float, guess: float) -> tuple[float, float]:
        """(이번에 반영할 비용, 남은 추정분). 실제 값이 왔으면 추정해 둔 만큼 먼저 상쇄."""
        if real > 0:
            off = min(real, est)
            return real - off, est - off
        if guess > 0:
            return guess, est + guess
        return 0.0, est

    # ------------------------------------------------------------------ 브로커 이벤트
    def on_broker_update(self, u: BrokerOrderUpdate) -> None:
        cid = self.by_broker.get(u.broker_id)
        if cid is None:
            if u.client_id and u.client_id in self.orders:
                cid = u.client_id
                self._bind(self.orders[cid], u.broker_id)
            else:
                self._handle_foreign(u)
                return
        o = self.orders[cid]
        now = self.clock.now()
        self._last_update[cid] = now
        # 1) 체결 차분
        f = self._fills[u.broker_id]
        new_qty = u.filled_qty
        if new_qty > f.qty:
            dq = new_qty - f.qty
            amt_total = (u.avg_fill_price or 0) * new_qty
            dprice = (amt_total - f.amount) / dq if dq else (u.avg_fill_price or 0)
            dcomm = max(0.0, u.commission - f.commission)
            dtax = max(0.0, u.tax - f.tax)
            if self.estimate_costs:
                # 12-08 실거래: 토스 체결 알림의 수수료·세금이 늘 0 이라 실거래 손익이 비용 없이 기록됐다 (페이퍼는 비용 포함).
                # 0 으로 오면 수수료율·거래세율로 추정해 넣고, 나중에 실제 값이 오면 추정한 만큼 빼서 두 번 세지 않는다
                dcomm, f.est_comm = self._est(dcomm, f.est_comm, dq * dprice * self.s.risk.commission_rate)
                if o.side == Side.SELL:
                    dtax, f.est_tax = self._est(dtax, f.est_tax, dq * dprice * self.s.risk.tax_rate(o.symbol))
            f.qty, f.amount, f.commission, f.tax = new_qty, amt_total, max(f.commission, u.commission), max(f.tax, u.tax)
            self._apply_fill(o, int(round(dq)), dprice, dcomm, dtax)
        # 2) 상태 (현재 broker_id 만 상태 결정, 이전 broker_id 의 REPLACED 등은 무시)
        if u.broker_id != o.broker_id:
            return
        mapped = BROKER_STATUS_MAP.get(u.status, None)
        if u.status == "CANCELED" and o.market_converted and o.remaining > 0 and o.purpose == Purpose.EXIT:
            # 취소 후 시장가 재주문 플로우
            o.market_converted = True
            spawn(self._replace_with_market(o))
            return
        if mapped is not None and o.active:
            if o.filled_qty >= o.qty:
                mapped = OrderState.FILLED
            o.state = mapped
        if o.state.terminal:
            self._finish(o)
        self._persist(o, u.event or u.status, {"filled": u.filled_qty, "avg": u.avg_fill_price})

    async def _replace_with_market(self, o: Order) -> None:
        n = len(o.broker_ids_history)
        cid = f"{o.client_id[:30]}-m{n}"
        o.order_type = OrderType.MARKET
        o.price = None
        o.cancel_requested = False
        await self._place(o, client_id=cid)

    def _apply_fill(self, o: Order, dq: int, price: float, comm: float, tax: float) -> None:
        if dq <= 0:
            return
        now = self.clock.now()
        self._last_fill_at[o.client_id] = now
        prev_avg_amt = o.avg_fill_price * o.filled_qty
        o.filled_qty += dq
        o.avg_fill_price = (prev_avg_amt + price * dq) / o.filled_qty
        o.commission += comm
        o.tax += tax
        if o.state in (OrderState.OPEN, OrderState.PENDING_SUBMIT):
            o.state = OrderState.PARTIALLY_FILLED if o.filled_qty < o.qty else OrderState.FILLED
        self._measure_slippage(o, dq, price)
        if o.purpose == Purpose.ENTRY:
            first = o.symbol not in self.pf.positions
            pos = self.pf.apply_entry_fill(o.symbol, self.name_of(o.symbol), dq, price, comm, now,
                                           self._stop_for.get(o.client_id, 0.0))
            if first:
                self.risk.on_entry_filled(o.symbol)
                if self.db:
                    self.db.log_signal(now, o.symbol, "ENTRY_FILL", price, {"qty": dq})
            # 손절가는 실제 체결가 기준으로 재조정 (스톱 거리 유지)
            sp = self._stop_for.get(o.client_id)
            sig = self._signal_px.get(o.client_id)
            if sp and sig and first:
                dist = sig - sp
                pos.stop_price = pos.initial_stop = max(sp, pos.avg_price - dist) if dist > 0 else sp
            self._log("info", f"{self.name_of(o.symbol)} 매수 체결 {dq}주 @ {fmt_px(o.symbol, price)}", "fill")
            if self.on_entry_filled:
                self.on_entry_filled(o.symbol, pos)
        else:
            net = self.pf.apply_exit_fill(o.client_id, o.symbol, dq, price, comm, tax,
                                          o.exit_reason or ExitReason.MANUAL, now)
            self._log("info", f"{self.name_of(o.symbol)} 매도 체결 {dq}주 @ {fmt_px(o.symbol, price)} "
                                     f"({fmt_money(market_of(o.symbol), net, signed=True)})", "fill")
            if self.on_exit_filled:
                self.on_exit_filled(o.symbol)
        if self.events:
            self.events.publish("fill", {"symbol": o.symbol, "side": o.side.value, "qty": dq, "price": price,
                                         "purpose": o.purpose.value,
                                         "reason": o.exit_reason.value if o.exit_reason else None})

    def _finish(self, o: Order) -> None:
        self._release(o)
        now = self.clock.now()
        if o.purpose == Purpose.EXIT:
            t = self.pf.finalize_exit(o.client_id, now)
            if t and self.db:
                self.db.insert_trade(t)
            if t:
                ex = getattr(t, "extra", {}) or {}
                risk = (t.entry_price - ex.get("initial_stop", 0)) if ex.get("initial_stop") else 0
                self._j("trade", s=t.symbol, name=t.name, entry_t=t.entry_time, exit_t=t.exit_time,
                        hold_s=(t.exit_time - t.entry_time).total_seconds(), qty=t.qty,
                        entry=t.entry_price, exit=t.exit_price, net=t.net_pnl, gross=t.gross_pnl, costs=t.costs,
                        reason=t.reason, peak=ex.get("peak"), low=ex.get("low"),
                        mfe_pct=(ex["peak"] / t.entry_price - 1) if ex.get("peak") else None,
                        mae_pct=(ex["low"] / t.entry_price - 1) if ex.get("low") else None,
                        r_mult=((t.exit_price - t.entry_price) / risk) if risk > 0 else None,
                        initial_stop=ex.get("initial_stop"), stage=ex.get("stage"), entry_meta=ex.get("meta"))
            pos = self.pf.positions.get(o.symbol)
            if pos:
                pos.exiting = False  # 잔량이 남았으면 다음 틱에서 다시 평가
            elif self.on_position_closed:
                self.on_position_closed(o.symbol)
        if self.on_order_done is not None and o.filled_qty > 0:
            try:
                self.on_order_done(o, t if o.purpose == Purpose.EXIT else None)
            except Exception:  # noqa: BLE001
                first_warn(log, "체결 알림 실패")
        if o.state == OrderState.REJECTED:
            self.risk.on_reject()
        if o.purpose == Purpose.ENTRY and o.state == OrderState.CANCELED and o.filled_qty == 0:
            self._log("info", f"{self.name_of(o.symbol)} 진입 미체결 취소")

    def _handle_foreign(self, u: BrokerOrderUpdate, force: bool = False) -> None:
        """봇이 만들지 않은(또는 아직 매핑 전인) 주문 이벤트.

        - force=True: 조건주문 이벤트로 '서버측 비상손절 발동 주문'임이 확인된 경우 → 청산 주문으로 등록
        - 그 외: 정정 응답보다 먼저 도착한 이벤트일 수 있으므로 보관했다가 매핑 시 재적용.
          사용자가 앱에서 직접 낸 주문(베이스라인 보유분 매매 등)은 건드리지 않는다.
        """
        pos = self.pf.positions.get(u.symbol)
        if force and pos and u.side == Side.SELL:
            o = Order(f"cond-{u.broker_id[:24]}", u.symbol, Side.SELL, int(u.quantity or pos.qty), OrderType.MARKET,
                      None, Purpose.EXIT, self.clock.now(), exit_reason=ExitReason.CATASTROPHE)
            o.state = OrderState.OPEN
            cur = self.active_order(u.symbol)
            if cur:
                spawn(self._cancel(cur, "비상 손절 발동"))
            self.orders[o.client_id] = o
            self.active_by_symbol[o.symbol] = o.client_id
            pos.exiting = True
            self._bind(o, u.broker_id)
            self._log("warn", f"{self.name_of(u.symbol)} 서버측 비상 손절 발동")
            if u.status:
                self.on_broker_update(u)
            return
        self._unknown[u.broker_id] = u
        if len(self._unknown) > 200:
            self._unknown.pop(next(iter(self._unknown)))

    def attach_conditional_trigger(self, triggered_order_id: str, symbol: str) -> None:
        """조건주문 이벤트(ORDERED)로 발동 주문 ID를 알게 되면 비상손절 주문으로 등록."""
        if triggered_order_id in self.by_broker:
            return
        u = self._unknown.pop(triggered_order_id, None)
        if u is None:
            u = BrokerOrderUpdate(triggered_order_id, symbol, Side.SELL, "PENDING",
                                  self.pf.positions[symbol].qty if symbol in self.pf.positions else 0, 0, None)
        u.client_id = None
        self._handle_foreign(u, force=True)

    # ------------------------------------------------------------------ 주기 관리
    def _j(self, kind: str, **data) -> None:
        if self.journal is not None:
            self.journal.write(self.clock.now(), kind, **data)

    async def _book(self, sym: str) -> dict | None:
        if not (self.get_book and self.ex.use_orderbook):
            return None
        try:
            b = await asyncio.wait_for(self.get_book(sym), timeout=1.0)
        except Exception:  # noqa: BLE001 — 호가를 못 받으면 기존 방식(현재가+N틱)
            return None
        return b if b and b.get("ask") and b.get("bid") and b["ask"] >= b["bid"] else None

    def _measure_slippage(self, o: Order, dq: int, price: float) -> None:
        """체결가가 판단 순간 가격보다 얼마나 불리했는지 (틱, bp). 양수 = 불리."""
        if self.on_fill is not None:
            try:
                self.on_fill(o.symbol, o.purpose.value, float(price), dq)
            except Exception:  # noqa: BLE001
                pass
        if not self.on_slippage and self.journal is None:
            return
        ref = self._signal_px.get(o.client_id) if o.purpose == Purpose.ENTRY else self._exit_ref.get(o.client_id)
        if not ref:
            return
        diff = (price - ref) if o.purpose == Purpose.ENTRY else (ref - price)
        t = tick_size(ref, self.sec_type(o.symbol)) or 1
        self._j("fill", s=o.symbol, purpose=o.purpose.value, px=price, ref=ref, qty=dq, ticks=diff / t,
                bps=diff / ref * 1e4, otype=o.order_type.value, reason=o.exit_reason.value if o.exit_reason else None)
        ticks, bps = diff / t, diff / ref * 1e4
        if self.odd_alert and ticks >= ODD_TICKS and bps >= ODD_BPS and o.client_id not in self._odd_sent and self.on_alert:
            self._odd_sent.add(o.client_id)
            self.on_alert("ODD_FILL", f"이상 체결: {self.name_of(o.symbol)} {'매수' if o.purpose == Purpose.ENTRY else '매도'} 체결가가 "
                                      f"판단 가격보다 {ticks:.0f}틱 ({bps / 100:.2f}%) 불리합니다 ({fmt_px(o.symbol, ref)} → {fmt_px(o.symbol, price)})")
        if not self.on_slippage:
            return
        try:
            self.on_slippage(o.purpose.value, ticks, bps, dq)
        except Exception:  # noqa: BLE001
            pass

    async def manage(self) -> None:
        now = self.clock.now()
        for o in list(self.active_orders()):
            if not o.broker_id or o.cancel_requested:
                continue
            age = (now - (o.last_action_at or o.created_at)).total_seconds()
            total_age = (now - o.created_at).total_seconds()
            lf = self._last_fill_at.get(o.client_id)
            if (self.odd_alert and lf is not None and o.filled_qty > 0 and o.remaining > 0 and self.on_alert
                    and (now - lf).total_seconds() >= STALL_S and ("stall:" + o.client_id) not in self._odd_sent):
                self._odd_sent.add("stall:" + o.client_id)
                self.on_alert("STALL", f"부분 체결 정체: {self.name_of(o.symbol)} {'매수' if o.purpose == Purpose.ENTRY else '매도'} "
                                       f"{o.filled_qty}주 체결 뒤 {int((now - lf).total_seconds())}초째 남은 {o.remaining}주가 안 채워집니다 "
                                       "(정정·취소 규칙은 그대로 진행)")
            try:
                if o.purpose == Purpose.ENTRY:
                    if self.risk.locked():
                        await self._cancel(o, "실거래 잠금")
                    elif total_age >= self.ex.entry_cancel_after_s:
                        await self._cancel(o, "진입 미체결 시간 초과")
                    elif age >= self.ex.reprice_after_s and o.reprice_count < self.ex.max_reprices \
                            and o.order_type == OrderType.LIMIT:
                        last = self.last_price(o.symbol)
                        sig = self._signal_px.get(o.client_id, o.price or 0)
                        if last:
                            np = add_ticks(last, self.s.strategy.entry_offset_ticks, self.sec_type(o.symbol))
                            cap = sig * (1 + self.s.strategy.max_vwap_extension / 3)
                            if np != o.price and np <= cap:
                                await self._modify(o, OrderType.LIMIT, float(np))
                            else:
                                o.reprice_count += 1
                                o.last_action_at = now
                elif o.purpose == Purpose.EXIT and o.order_type == OrderType.LIMIT:
                    if age >= self.ex.reprice_after_s:
                        # 개장 직후에는 급하지 않은 청산을 시장가로 넘기지 않고 지정가로 몇 번 더 따라간다
                        if o.reprice_count < self.ex.max_reprices + (4 if self.protecting() else 0):
                            last = self.last_price(o.symbol)
                            if last:
                                np = add_ticks(last, -(o.reprice_count + 1), self.sec_type(o.symbol))
                                await self._modify(o, OrderType.LIMIT, float(np))
                        elif self.ex.exit_market_after_reprices:
                            await self._to_market(o)
                # WS 이벤트 누락 대비 폴링
                lu = self._last_update.get(o.client_id)
                if lu is None or (now - lu).total_seconds() >= self.ex.order_poll_s:
                    self._last_update[o.client_id] = now
                    await self._refresh(o)
            except Exception as e:  # pragma: no cover - 방어
                log.exception("manage error %s", e)

    async def cancel_all(self, purpose: Purpose | None = None, why: str = "") -> None:
        for o in list(self.active_orders()):
            if purpose is None or o.purpose == purpose:
                await self._cancel(o, why)

    def restore(self, orders: list[Order]) -> None:
        for o in orders:
            self.orders[o.client_id] = o
            if o.broker_id:
                self.by_broker[o.broker_id] = o.client_id
            if o.active:
                self.active_by_symbol[o.symbol] = o.client_id
