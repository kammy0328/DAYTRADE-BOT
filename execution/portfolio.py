"""봇이 관리하는 포지션 장부.

봇은 '자신이 연 포지션'만 관리한다. 같은 계좌에 사용자가 따로 보유한 종목은
베이스라인(장 시작 시 보유수량)으로 분리해 절대 청산하지 않는다.
"""
from __future__ import annotations

from datetime import datetime

from core.models import ExitReason, Position, Trade


class Portfolio:
    def __init__(self, settings):
        self.s = settings
        self.positions: dict[str, Position] = {}
        self.realized_today = 0.0
        self.trades: list[Trade] = []
        self.baseline: dict[str, int] = {}   # 봇 시작 전부터 있던 보유 수량 (건드리지 않음)
        self._exit_acc: dict[str, dict] = {}  # client_id -> 누적
        self.on_trade = None  # callback(Trade)

    # ------------------------------------------------------------------ 비용
    def est_exit_cost(self, price: float, qty: int, symbol: str = "") -> float:
        amt = price * qty
        return amt * (self.s.risk.commission_rate + self.s.risk.tax_rate(symbol))

    def roundtrip_cost_pct(self, symbol: str = "") -> float:
        return self.s.risk.commission_rate * 2 + self.s.risk.tax_rate(symbol)

    # ------------------------------------------------------------------ 체결 반영
    def apply_entry_fill(self, symbol: str, name: str, qty: int, price: float, commission: float,
                         now: datetime, stop: float = 0.0) -> Position:
        p = self.positions.get(symbol)
        if p is None:
            p = Position(symbol=symbol, name=name, qty=0, avg_price=price, entry_time=now, peak_price=price,
                         stop_price=stop, initial_stop=stop)
            self.positions[symbol] = p
        total = p.avg_price * p.qty + price * qty
        p.qty += qty
        p.initial_qty = max(p.initial_qty, p.qty)
        p.avg_price = total / p.qty
        p.entry_cost += commission
        p.last_price = price
        p.peak_price = max(p.peak_price, price)
        return p

    def apply_exit_fill(self, client_id: str, symbol: str, qty: int, price: float, commission: float, tax: float,
                        reason: ExitReason, now: datetime) -> float:
        p = self.positions.get(symbol)
        if p is None or qty <= 0:
            return 0.0
        qty = min(qty, p.qty)
        entry_cost_share = p.entry_cost * qty / p.qty if p.qty else 0.0
        gross = (price - p.avg_price) * qty
        costs = commission + tax + entry_cost_share
        net = gross - costs
        p.entry_cost -= entry_cost_share
        p.qty -= qty
        p.realized_pnl += net
        p.last_price = price
        self.realized_today += net
        acc = self._exit_acc.setdefault(client_id, {"symbol": symbol, "name": p.name, "qty": 0, "amt": 0.0,
                                                    "gross": 0.0, "costs": 0.0, "net": 0.0,
                                                    "entry_price": p.avg_price, "entry_time": p.entry_time,
                                                    "reason": reason})
        acc["extra"] = {"peak": max(p.peak_price, price), "low": min(p.low_price or price, price),
                        "initial_stop": p.initial_stop, "stage": p.stage, "meta": p.entry_meta}
        acc["qty"] += qty
        acc["amt"] += price * qty
        acc["gross"] += gross
        acc["costs"] += costs
        acc["net"] += net
        acc["reason"] = reason
        if p.qty <= 0:
            del self.positions[symbol]
        return net

    def finalize_exit(self, client_id: str, now: datetime) -> Trade | None:
        acc = self._exit_acc.pop(client_id, None)
        if not acc or acc["qty"] <= 0:
            return None
        t = Trade(symbol=acc["symbol"], name=acc["name"], entry_time=acc["entry_time"], exit_time=now,
                  qty=acc["qty"], entry_price=acc["entry_price"], exit_price=acc["amt"] / acc["qty"],
                  gross_pnl=acc["gross"], costs=acc["costs"], net_pnl=acc["net"], reason=acc["reason"])
        t.extra = acc.get("extra", {})
        self.trades.append(t)
        if self.on_trade:
            self.on_trade(t)
        return t

    # ------------------------------------------------------------------ 평가
    def mark(self, symbol: str, price: float) -> None:
        p = self.positions.get(symbol)
        if p:
            p.last_price = price
            p.low_price = min(p.low_price or price, price)

    def unrealized_net(self) -> float:
        total = 0.0
        for p in self.positions.values():
            px = p.last_price or p.avg_price
            total += (px - p.avg_price) * p.qty - self.est_exit_cost(px, p.qty, p.symbol) - p.entry_cost
        return total

    def daily_pnl(self) -> float:
        return self.realized_today + self.unrealized_net()

    def exposure(self) -> float:
        return sum((p.last_price or p.avg_price) * p.qty for p in self.positions.values())

    def bot_qty_from_broker(self, symbol: str, broker_qty: int) -> int:
        return max(0, broker_qty - self.baseline.get(symbol, 0))
