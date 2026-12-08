"""REST API 그룹별 토큰 버킷 레이트 리미터.

- 토스는 '클라이언트 × API 그룹' 단위로 초당 호출 수를 제한한다.
- 그룹마다 독립 버킷, 09:00~09:10 피크 한도 자동 적용.
- 응답 헤더 X-RateLimit-Limit 로 실제 한도를 학습, 429 시 Retry-After 만큼 해당 그룹 정지.
- 우선순위: 주문/취소(청산)는 priority=0 으로 대기열 앞에 선다.
"""
from __future__ import annotations

import asyncio
import heapq
import itertools
import time
from typing import Callable


class _Bucket:
    def __init__(self, rate: float):
        self.rate = max(rate, 0.1)
        self.capacity = max(1.0, rate)
        self.tokens = self.capacity
        self.updated = time.monotonic()
        self.blocked_until = 0.0
        self.waiters: list = []  # heap of (priority, seq, future)
        self.lock = asyncio.Lock()

    def refill(self, now: float) -> None:
        self.tokens = min(self.capacity, self.tokens + (now - self.updated) * self.rate)
        self.updated = now


SHADOW_PRIO = 9          # 이 우선순위 이상은 실거래 옆 페이퍼(지금 전략·후보 전략)의 조회
SHADOW_SHARE = 0.4       # 페이퍼 조회는 그룹 한도의 40% 안에서만 (나머지 60% 이상은 항상 실거래 몫)


class RateLimiter:
    def __init__(self, limits: dict[str, float], safety: float = 0.8,
                 peak_limits: dict[str, float] | None = None, is_peak: Callable[[], bool] | None = None):
        self._base = {k: float(v) for k, v in limits.items()}
        self._peak = {k: float(v) for k, v in (peak_limits or {}).items()}
        self._safety = safety
        self._is_peak = is_peak or (lambda: False)
        self._buckets: dict[str, _Bucket] = {}
        self._seq = itertools.count()
        self.learned: dict[str, float] = {}
        self.stats: dict[str, int] = {}

    def _rate_for(self, group: str) -> float:
        if group.endswith(":shadow"):
            return max(0.2, self._rate_for(group[:-7]) * SHADOW_SHARE)
        base = self.learned.get(group, self._base.get(group, 1.0))
        if self._is_peak() and group in self._peak:
            base = min(base, self._peak[group])
        return max(0.5, base * self._safety)

    def _bucket(self, group: str) -> _Bucket:
        b = self._buckets.get(group)
        rate = self._rate_for(group)
        if b is None:
            b = self._buckets[group] = _Bucket(rate)
        elif abs(b.rate - rate) > 1e-9:
            b.rate = rate
            b.capacity = max(1.0, rate)
            b.tokens = min(b.tokens, b.capacity)
        return b

    async def acquire(self, group: str, priority: int = 5) -> None:
        if priority >= SHADOW_PRIO and not group.endswith(":shadow"):
            await self.acquire(group + ":shadow", 5)      # 페이퍼 몫 버킷을 먼저 통과해야 본 버킷으로
        b = self._bucket(group)
        while True:
            async with b.lock:
                now = time.monotonic()
                b.refill(now)
                wait = 0.0
                if now < b.blocked_until:
                    wait = b.blocked_until - now
                elif b.tokens >= 1.0 and (not b.waiters or b.waiters[0][0] >= priority):
                    b.tokens -= 1.0
                    self.stats[group] = self.stats.get(group, 0) + 1
                    return
                else:
                    wait = max(0.0, (1.0 - b.tokens) / b.rate)
                entry = (priority, next(self._seq))
                heapq.heappush(b.waiters, entry)
            try:
                await asyncio.sleep(max(wait, 0.01))
            finally:
                async with b.lock:
                    try:
                        b.waiters.remove(entry)
                        heapq.heapify(b.waiters)
                    except ValueError:
                        pass

    def observe_headers(self, group: str, headers) -> None:
        try:
            lim = headers.get("X-RateLimit-Limit")
            if lim:
                v = float(lim)
                if v > 0 and abs(self.learned.get(group, -1) - v) > 1e-9:
                    self.learned[group] = v
        except (TypeError, ValueError):
            pass

    def penalize(self, group: str, retry_after_s: float) -> None:
        b = self._bucket(group)
        b.blocked_until = max(b.blocked_until, time.monotonic() + max(0.5, retry_after_s))
        b.tokens = 0.0
