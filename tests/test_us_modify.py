"""미국 주식 정정: 수량 없이 가격만, 시장가 전환은 취소 후 새 시장가 주문 (토스: us-modify-quantity-not-supported)."""
import asyncio

import pytest

from broker.base_client import BrokerError
from broker.toss_client import TossClient
from core.models import OrderType


class Rec(TossClient):
    def __init__(self):            # 네트워크·설정 없이 요청 몸통만 확인
        self.sent = []

    def _need_trading(self):
        return None

    async def _request(self, method, path, group, params=None, body=None, **k):
        self.sent.append((path, body))
        return {"orderId": "new1"}


def test_us_price_modify_omits_quantity_and_uses_us_ticks():
    c = Rec()
    asyncio.run(c.modify_order("o1", 3, OrderType.LIMIT, 64.0, symbol="RBLX"))
    path, body = c.sent[0]
    assert path.endswith("/o1/modify") and "quantity" not in body and body["price"] == "64.00"


def test_kr_modify_keeps_quantity():
    c = Rec()
    asyncio.run(c.modify_order("o1", 3, OrderType.LIMIT, 70000.0, symbol="005930"))
    assert c.sent[0][1]["quantity"] == "3" and c.sent[0][1]["price"] == "70000"


def test_us_market_switch_is_refused_locally():
    with pytest.raises(BrokerError) as e:
        asyncio.run(Rec().modify_order("o1", 3, OrderType.MARKET, None, symbol="RBLX"))
    assert e.value.code == "modify-restricted"         # → order_manager 가 취소 후 시장가 새 주문
