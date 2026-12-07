"""호가단위.

국내(KRX, 2023-01-25 개정, 코스피·코스닥 통일): 가격대별 1~1,000원. ETF/ETN 은 2,000원 미만 1원, 이상 5원.
미국: $1 이상 $0.01, $1 미만 $0.0001 (Reg NMS Rule 612).
security_type 이 'US_' 로 시작하면 미국 규칙을 쓴다 (core.market.sec_of 참고).
주문 가격이 호가단위에 맞지 않으면 브로커가 주문을 거부하므로 반드시 보정한다.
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


def is_us(security_type: str) -> bool:
    return security_type.startswith("US")


def tick_size(price: float, security_type: str = "STOCK") -> float:
    if is_us(security_type):
        return 0.01 if price >= 1 else 0.0001
    if security_type in ("ETF", "ETN"):
        return 1 if price < 2_000 else 5
    for limit, tick in _STOCK_TABLE:
        if price < limit:
            return tick
    return 1_000


def _us_round(v: float, t: float) -> float:
    return round(v, 2 if t >= 0.01 else 4)


def round_to_tick(price: float, direction: str = "nearest", security_type: str = "STOCK") -> float:
    """direction: 'up' | 'down' | 'nearest'. 국내는 int, 미국은 소수 float 반환."""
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
    if is_us(security_type):
        return _us_round(v, t)
    # 경계 구간에서 틱이 바뀌는 경우 한 번 더 정렬
    t2 = tick_size(v, security_type)
    if v % t2:
        v = (math.ceil(v / t2) if direction == "up" else math.floor(v / t2)) * t2
    return int(v)


def add_ticks(price: float, n: int, security_type: str = "STOCK") -> float:
    """현재 가격에서 n틱 위(+)/아래(-) 가격."""
    p = round_to_tick(price, "nearest", security_type)
    for _ in range(abs(n)):
        if n > 0:
            t = tick_size(p, security_type)
            p = p + t
        else:
            t = tick_size(p - (1e-6 if is_us(security_type) else 1), security_type)
            p = p - t
        if is_us(security_type):
            p = _us_round(p, t)
    return p if is_us(security_type) else int(p)


def fmt_price(price: float, security_type: str = "STOCK") -> str:
    """주문 API 로 보낼 가격 문자열."""
    if is_us(security_type):
        return f"{price:.2f}" if price >= 1 else f"{price:.4f}"
    return str(int(round(price)))
