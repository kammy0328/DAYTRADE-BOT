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


# 한꺼번에 나갈 수 있는 양(버킷 크기)은 1초 치의 20%. 12-25: 예전에는 1초 치를 통째로 모아 둘 수 있어서, 한동안 조용하다가
# 요청이 몰리면 첫 1초에 '모아 둔 것 + 그 1초 동안 채워진 것' = 한도의 1.5배가 나갔다 (한도 10회에 15회, 20회에 31회로 재 봄).
# 하루 50~190번씩 나던 '한도 초과(429)'가 이것이다. 안전 여유(80%)와 합쳐 어느 1초에도 한도의 96%를 넘지 않게 한다.
BURST = 0.2
# 주문·조건주문은 예전처럼 1초 치를 한꺼번에 낼 수 있게 둔다: 청산 여러 건이 동시에 나갈 때 뒤의 것이 밀리면 안 되고,
# 주문은 몰아서 1초 넘게 이어지는 일이 없어 위의 문제가 생기지 않는다 (이 그룹에서 한도 초과가 난 기록도 없다)
FULL_BURST = ("ORDER", "CONDITIONAL_ORDER")


def _capacity(rate: float, group: str = "") -> float:
    if group in FULL_BURST:
        return max(1.0, rate)
    return max(1.0, rate * BURST)


class _Bucket:
    def __init__(self, rate: float, group: str = ""):
        self.rate = max(rate, 0.1)
        self.capacity = _capacity(rate, group)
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
        # 12-09: 하루 429(한도 초과) 151회 → 429 가 난 그룹은 속도를 15%씩 낮추고(최저 40%), 1분 조용하면 분당 5%씩 되돌린다
        self._adapt: dict[str, tuple[float, float]] = {}      # 그룹 → (배율, 마지막 429 시각)
        self.hits429: dict[str, int] = {}

    def _factor(self, group: str) -> float:
        f, at = self._adapt.get(group, (1.0, 0.0))
        if f >= 1.0:
            return 1.0
        calm_min = (time.monotonic() - at) / 60.0
        return min(1.0, f + max(0.0, calm_min - 1.0) * 0.05)

    def _rate_for(self, group: str) -> float:
        if group.endswith(":shadow"):
            return max(0.2, self._rate_for(group[:-7]) * SHADOW_SHARE)
        base = self.learned.get(group, self._base.get(group, 1.0))
        if self._is_peak() and group in self._peak:
            base = min(base, self._peak[group])
        return max(0.5, base * self._safety * self._factor(group))

    def _bucket(self, group: str) -> _Bucket:
        b = self._buckets.get(group)
        rate = self._rate_for(group)
        if b is None:
            b = self._buckets[group] = _Bucket(rate, group)
        elif abs(b.rate - rate) > 1e-9:
            b.rate = rate
            b.capacity = _capacity(rate, group)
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
        now = time.monotonic()
        self.hits429[group] = self.hits429.get(group, 0) + 1
        self._adapt[group] = (max(0.4, self._factor(group) * 0.85), now)
        b = self._bucket(group)
        b.blocked_until = max(b.blocked_until, now + max(0.5, retry_after_s))
        b.tokens = 0.0
        sb = self._bucket(group + ":shadow")             # 페이퍼 몫은 더 오래 쉬게 해 실거래가 먼저 숨을 돌림
        sb.blocked_until = max(sb.blocked_until, now + max(1.5, 3 * retry_after_s))
        sb.tokens = 0.0
