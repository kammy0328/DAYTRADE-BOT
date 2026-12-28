"""브로커 추상 인터페이스.

TossClient(실계좌), PaperBroker(가상 체결), DemoMarket(가상 시세) 모두 이 인터페이스를 따른다.
시세 계열(MarketData)과 계좌/주문 계열(Trading)을 나눠, 페이퍼 모드에서는
'실시간 시세 = 토스, 주문 = 가상'으로 조합할 수 있게 한다.
"""
from __future__ import annotations

import abc
from dataclasses import dataclass, field
from datetime import datetime
from typing import Awaitable, Callable, Optional

from core.models import BrokerOrderUpdate, OrderType, Side, Tick


class BrokerError(Exception):
    def __init__(self, status: int, code: str, message: str = "", data=None):
        super().__init__(f"[{status} {code}] {message}")
        self.status = status
        self.code = code
        self.message = message
        self.data = data

    @property
    def is_reject(self) -> bool:
        return self.status in (400, 409, 422)

    @property
    def ip_blocked(self) -> bool:
        return self.code in ("ip-not-allowed", "access_denied")


@dataclass
class StockInfo:
    symbol: str
    name: str
    market: str = ""
    security_type: str = "STOCK"
    is_common: bool = True
    status: str = "ACTIVE"
    suspended: bool = False
    liquidation: bool = False
    en_name: str = ""


@dataclass
class RankingItem:
    rank: int
    symbol: str
    last_price: float
    base_price: float
    change_rate: float
    volume: float
    amount: float


@dataclass
class Holding:
    symbol: str
    name: str
    qty: int
    avg_price: float
    last_price: float


@dataclass
class Warning_:
    type: str
    start: Optional[str] = None
    end: Optional[str] = None


@dataclass
class ConnState:
    connected: bool = False
    last_msg_mono: float = 0.0
    reconnects: int = 0
    subscribed: list = field(default_factory=list)
    rejected: list = field(default_factory=list)
    last_error: str = ""
    down_since_mono: float = 0.0


TickHandler = Callable[[Tick], None]
OrderHandler = Callable[[BrokerOrderUpdate], None]
CondHandler = Callable[[dict], None]


class MarketDataClient(abc.ABC):
    """시세·종목 정보 + 실시간 체결 스트림."""

    on_tick: Optional[TickHandler] = None
    on_orderbook: Optional[Callable[[str, dict], None]] = None
    on_reconnected: Optional[Callable[[], Awaitable[None]]] = None
    conn: ConnState

    async def start(self) -> None: ...
    async def close(self) -> None: ...

    def tick_volume_partial(self, market: str) -> bool:
        """실시간 체결 스트림이 그 시장 전체 거래량의 일부만 보내는지 (그러면 스캐너가 순위 거래량으로 RVOL 을 맞춘다)."""
        return False

    @abc.abstractmethod
    async def get_candles_1m(self, symbol: str, count: int = 200, before: datetime | None = None) -> list[dict]:
        """[{t: datetime, o,h,l,c,v}] 오래된 순"""

    @abc.abstractmethod
    async def get_daily_candles(self, symbol: str, count: int = 2) -> list[dict]: ...

    @abc.abstractmethod
    async def get_rankings(self, kind: str = "MARKET_TRADING_AMOUNT", count: int = 100,
                           exclude_caution: bool = True, market: str = "KR") -> list[RankingItem]: ...

    @abc.abstractmethod
    async def get_stocks(self, symbols: list[str]) -> dict[str, StockInfo]: ...

    @abc.abstractmethod
    async def get_warnings(self, symbol: str) -> list[Warning_]: ...

    @abc.abstractmethod
    async def get_price_limits(self, symbol: str) -> tuple[float | None, float | None]: ...

    @abc.abstractmethod
    async def get_index_prices(self, symbols: list[str]) -> dict[str, float]: ...

    @abc.abstractmethod
    async def get_index_candles_1m(self, symbol: str, count: int = 200) -> list[dict]: ...

    @abc.abstractmethod
    async def get_index_prev_close(self, symbol: str) -> float | None: ...

    @abc.abstractmethod
    async def get_market_calendar(self, market: str = "KR") -> dict | None:
        """오늘 정규장 {startTime, endTime, [singlePriceAuctionStartTime]} (KST 표기), 휴장이면 None"""

    @abc.abstractmethod
    async def set_tick_subscriptions(self, symbols: list[str], market: str = "KR") -> None:
        """시장별 실시간 체결 구독 목록 전체 교체 (선언형)."""


class TradingClient(abc.ABC):
    """계좌·주문. live=TossClient, paper/demo=PaperBroker."""

    on_order_update: Optional[OrderHandler] = None
    on_conditional_update: Optional[CondHandler] = None

    async def start(self) -> None: ...
    async def close(self) -> None: ...

    @abc.abstractmethod
    async def place_order(self, client_id: str, symbol: str, side: Side, qty: int,
                          order_type: OrderType, price: float | None) -> str:
        """broker orderId 반환. 실패 시 BrokerError."""

    @abc.abstractmethod
    async def modify_order(self, broker_id: str, qty: int, order_type: OrderType, price: float | None,
                           symbol: str | None = None) -> str:
        """정정 후 새 orderId 반환 (토스는 정정 시 신규 주문으로 대체됨)."""

    @abc.abstractmethod
    async def cancel_order(self, broker_id: str) -> None: ...

    @abc.abstractmethod
    async def get_order(self, broker_id: str) -> BrokerOrderUpdate: ...

    @abc.abstractmethod
    async def get_open_orders(self) -> list[BrokerOrderUpdate]: ...

    @abc.abstractmethod
    async def get_holdings(self, market: str = "KR") -> list[Holding]: ...

    @abc.abstractmethod
    async def get_buying_power(self, market: str = "KR") -> float: ...

    @abc.abstractmethod
    async def get_commission_rate(self, market: str = "KR") -> float | None: ...

    @abc.abstractmethod
    async def place_stop_conditional(self, client_id: str, symbol: str, qty: int, trigger: float,
                                     expire_date: str) -> str:
        """서버측 비상 손절(SINGLE, SELL, MARKET). conditionalOrderId 반환."""

    @abc.abstractmethod
    async def cancel_conditional(self, cond_id: str) -> None: ...

    @abc.abstractmethod
    async def list_open_conditionals(self) -> list[dict]: ...

    @property
    def is_live(self) -> bool:
        return False
