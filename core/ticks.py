"""KRX 호가단위 (2023-01-25 개정 기준, 코스피·코스닥 통일).

ETF/ETN 은 2,000원 미만 1원, 이상 5원.
주문 가격이 호가단위에 맞지 않으면 토스 API가 400 invalid-request 를 반환하므로 반드시 보정한다.
"""
from __future__ import annotations

import math

_STOCK_TABLE = (
    (2_000, 1),
    (5_000, 5),
    (20_000, 10),
    (50_000, 50),
    (200_000, 100),
    (500_000, 500),
    (float("inf"), 1_000),
)


def tick_size(price: float, security_type: str = "STOCK") -> int:
    if security_type in ("ETF", "ETN"):
        return 1 if price < 2_000 else 5
    for limit, tick in _STOCK_TABLE:
        if price < limit:
            return tick
    return 1_000


def round_to_tick(price: float, direction: str = "nearest", security_type: str = "STOCK") -> int:
    """direction: 'up' | 'down' | 'nearest'"""
    if price <= 0:
        return 0
    t = tick_size(price, security_type)
    q = price / t
    if direction == "up":
        v = math.ceil(q - 1e-9) * t
    elif direction == "down":
        v = math.floor(q + 1e-9) * t
    else:
        v = round(q) * t
    # 경계 구간에서 틱이 바뀌는 경우 한 번 더 정렬
    t2 = tick_size(v, security_type)
    if v % t2:
        v = (math.ceil(v / t2) if direction == "up" else math.floor(v / t2)) * t2
    return int(v)


def add_ticks(price: float, n: int, security_type: str = "STOCK") -> int:
    """현재 가격에서 n틱 위(+)/아래(-) 가격."""
    p = round_to_tick(price, "nearest", security_type)
    step = 1 if n >= 0 else -1
    for _ in range(abs(n)):
        if step > 0:
            p = p + tick_size(p, security_type)
        else:
            p = p - tick_size(p - 1, security_type)
    return int(p)
