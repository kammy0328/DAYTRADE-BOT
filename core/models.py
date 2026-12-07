from __future__ import annotations

import enum
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from typing import Optional


class Side(str, enum.Enum):
    BUY = "BUY"
    SELL = "SELL"


class OrderType(str, enum.Enum):
    LIMIT = "LIMIT"
    MARKET = "MARKET"


class OrderState(str, enum.Enum):
    PENDING_SUBMIT = "PENDING_SUBMIT"
    OPEN = "OPEN"
    PARTIALLY_FILLED = "PARTIALLY_FILLED"
    FILLED = "FILLED"
    CANCELED = "CANCELED"
    REJECTED = "REJECTED"

    @property
    def terminal(self) -> bool:
        return self in (OrderState.FILLED, OrderState.CANCELED, OrderState.REJECTED)


class Purpose(str, enum.Enum):
    ENTRY = "ENTRY"
    EXIT = "EXIT"


class ExitReason(str, enum.Enum):
    STOP_LOSS = "STOP_LOSS"
    TRAILING_STOP = "TRAILING_STOP"
    TAKE_PROFIT = "TAKE_PROFIT"
    TIME_CUT = "TIME_CUT"
    MARKET_CLOSE = "MARKET_CLOSE"
    KILL_SWITCH = "KILL_SWITCH"
    MANUAL = "MANUAL"
    CATASTROPHE = "CATASTROPHE"  # 서버측 조건주문 손절이 발동한 경우
    REGIME_EXIT = "REGIME_EXIT"  # 시장이 회복(필터 해제)돼 하락장 인버스 보유분 정리

    @property
    def urgent(self) -> bool:
        return self in (ExitReason.STOP_LOSS, ExitReason.KILL_SWITCH, ExitReason.MARKET_CLOSE,
                        ExitReason.MANUAL, ExitReason.CATASTROPHE, ExitReason.REGIME_EXIT)


# 토스 주문 상태(OrderStatus) → 내부 상태
BROKER_STATUS_MAP = {
    "PENDING": OrderState.OPEN,
    "PENDING_CANCEL": None,      # 상태 유지 (취소 처리중)
    "PENDING_REPLACE": None,
    "PARTIAL_FILLED": OrderState.PARTIALLY_FILLED,
    "FILLED": OrderState.FILLED,
    "CANCELED": OrderState.CANCELED,
    "REJECTED": OrderState.REJECTED,
    "CANCEL_REJECTED": None,
    "REPLACE_REJECTED": None,
    "REPLACED": None,            # 원주문이 신규 주문으로 대체됨 (새 orderId 추적)
}


def new_client_id(prefix: str = "dtb") -> str:
    # 토스: 최대 36자, 영숫자 - _
    return f"{prefix}-{uuid.uuid4().hex[:28]}"


@dataclass
class Tick:
    symbol: str
    price: float
    volume: float
    ts: datetime


@dataclass
class Candle:
    symbol: str
    start: datetime
    interval_min: int
    open: float
    high: float
    low: float
    close: float
    volume: float = 0.0
    amount: float = 0.0
    closed: bool = False
    up_vol: float = 0.0      # 틱 규칙(직전가 대비 상승) 체결량 — 체결강도 근사
    down_vol: float = 0.0

    @property
    def strength(self) -> float | None:
        """체결강도 근사(%) = 상승틱 체결량 / 하락틱 체결량 × 100. 틱 데이터가 없으면 None."""
        if self.up_vol + self.down_vol <= 0:
            return None
        return self.up_vol / self.down_vol * 100 if self.down_vol > 0 else 999.0

    @property
    def close_location(self) -> float:
        """봉 안에서 종가 위치 (0=저가, 1=고가). 1분봉만으로 계산 가능한 매수 우위 대용 지표."""
        rng = self.high - self.low
        return (self.close - self.low) / rng if rng > 0 else 0.5

    def to_dict(self) -> dict:
        return {"t": int(self.start.timestamp()), "o": self.open, "h": self.high, "l": self.low,
                "c": self.close, "v": self.volume, "closed": self.closed}


@dataclass
class BrokerOrderUpdate:
    """브로커(WS personal:order / REST 상세)에서 받은 주문 상태 스냅샷."""
    broker_id: str
    symbol: str
    side: Side
    status: str              # 토스 원본 상태 문자열
    quantity: float
    filled_qty: float
    avg_fill_price: float | None
    commission: float = 0.0
    tax: float = 0.0
    event: str = ""
    client_id: str | None = None
    price: float | None = None
    order_type: str | None = None
    ts: datetime | None = None


@dataclass
class Order:
    client_id: str
    symbol: str
    side: Side
    qty: int
    order_type: OrderType
    price: Optional[float]
    purpose: Purpose
    created_at: datetime
    exit_reason: Optional[ExitReason] = None
    broker_id: Optional[str] = None
    state: OrderState = OrderState.PENDING_SUBMIT
    filled_qty: int = 0
    avg_fill_price: float = 0.0
    commission: float = 0.0
    tax: float = 0.0
    reprice_count: int = 0
    last_action_at: Optional[datetime] = None
    cancel_requested: bool = False
    market_converted: bool = False
    broker_ids_history: list = field(default_factory=list)
    reject_reason: str = ""

    @property
    def remaining(self) -> int:
        return max(0, self.qty - self.filled_qty)

    @property
    def active(self) -> bool:
        return not self.state.terminal

    def to_dict(self) -> dict:
        return {
            "client_id": self.client_id, "broker_id": self.broker_id, "symbol": self.symbol,
            "side": self.side.value, "qty": self.qty, "order_type": self.order_type.value,
            "price": self.price, "purpose": self.purpose.value,
            "exit_reason": self.exit_reason.value if self.exit_reason else None,
            "state": self.state.value, "filled_qty": self.filled_qty, "avg_fill_price": self.avg_fill_price,
            "reprice_count": self.reprice_count, "created_at": self.created_at.isoformat(),
        }


@dataclass
class Position:
    symbol: str
    name: str
    qty: int
    avg_price: float
    entry_time: datetime
    initial_qty: int = 0
    peak_price: float = 0.0
    stop_price: float = 0.0
    initial_stop: float = 0.0
    trail_active: bool = False
    partial_taken: bool = False
    breakeven_set: bool = False
    entry_cost: float = 0.0          # 매수 수수료 누적
    realized_pnl: float = 0.0        # 부분청산 실현손익(순)
    last_price: float = 0.0
    catastrophe_id: Optional[str] = None
    adopted: bool = False            # 재시작/대사로 인수한 포지션
    exiting: bool = False
    stage: str = "INITIAL"           # 단계별 청산: INITIAL → TRAILING (1차 익절·본절 고정 후)
    low_price: float = 0.0           # 보유 중 최저가 (MAE 기록용)
    entry_meta: dict = field(default_factory=dict)   # 진입 순간 특징값 (연구 일지용)

    def unrealized(self, price: float | None = None) -> float:
        p = price if price is not None else (self.last_price or self.avg_price)
        return (p - self.avg_price) * self.qty

    def pnl_pct(self, price: float | None = None) -> float:
        p = price if price is not None else (self.last_price or self.avg_price)
        return (p / self.avg_price - 1.0) if self.avg_price else 0.0

    def to_dict(self, now: datetime | None = None) -> dict:
        held = (now - self.entry_time).total_seconds() if now else 0
        return {
            "symbol": self.symbol, "name": self.name, "qty": self.qty, "avg_price": self.avg_price,
            "last_price": self.last_price, "peak_price": self.peak_price, "stop_price": self.stop_price,
            "initial_stop": self.initial_stop, "trail_active": self.trail_active,
            "partial_taken": self.partial_taken, "pnl_pct": self.pnl_pct(), "unrealized": self.unrealized(),
            "realized": self.realized_pnl, "held_s": held, "entry_time": self.entry_time.isoformat(),
            "adopted": self.adopted, "exiting": self.exiting,
            "catastrophe": bool(self.catastrophe_id), "stage": self.stage,
        }


@dataclass
class EntrySignal:
    symbol: str
    price: float
    stop_hint: float | None
    reason: str
    score: float = 0.0
    atr: float | None = None


@dataclass
class ExitSignal:
    symbol: str
    reason: ExitReason
    qty: int
    note: str = ""


@dataclass
class Trade:
    """왕복 1회(진입→전량청산) 또는 부분 청산 단위 기록."""
    symbol: str
    name: str
    entry_time: datetime
    exit_time: datetime
    qty: int
    entry_price: float
    exit_price: float
    gross_pnl: float
    costs: float
    net_pnl: float
    reason: ExitReason
    extra: dict = field(default_factory=dict, compare=False, repr=False)   # 연구 일지용 (고점·저점·진입 특징값)

    @property
    def ret(self) -> float:
        base = self.entry_price * self.qty
        return self.net_pnl / base if base else 0.0
