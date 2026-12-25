"""API 호출 한도: 한동안 조용하다가 요청이 몰려도 어느 1초에도 한도를 넘지 않는다 (12-25, broker/rate_limiter.py).

PC 기록(data_quality.json)에 '한도 초과 대기'가 하루 50~190회 남아 있었다 (12-24 국내 152회: 수급 조회 104 · 분봉 39).
버킷이 1초 치를 통째로 모아 둘 수 있어서, 조용하다가 몰리면 첫 1초에 한도의 1.5배가 나갔다 (재 보니 한도 10회에 15회)."""
import asyncio
import time

from broker.rate_limiter import BURST, RateLimiter, _capacity


async def _busiest_second(limit: float, n: int, group: str = "G") -> tuple[int, float]:
    lim = RateLimiter({group: limit})
    await lim.acquire(group)
    await asyncio.sleep(1.15)                                 # 한동안 조용 → 모아 둘 수 있는 만큼 모임
    stamps = []

    async def one():
        await lim.acquire(group)
        stamps.append(time.monotonic())
    await asyncio.gather(*[one() for _ in range(n)])
    stamps.sort()
    worst = max(sum(1 for t in stamps if s <= t < s + 1.0) for s in stamps)
    return worst, stamps[-1] - stamps[0]


async def test_burst_after_idle_stays_under_limit():
    worst, took = await _busiest_second(10, 30)
    assert worst <= 10, worst                                 # 예전: 15
    assert took < 6.0                                         # 30개를 초당 8개로: 3.6초 안팎 (빌드 서버의 시계 오차 여유)


async def test_small_limit_group_also_stays_under_limit():
    worst, _ = await _busiest_second(5, 12)
    assert worst <= 5, worst                                  # 예전: 7


async def test_orders_keep_immediate_burst():
    """주문은 동시에 여러 건이 나가도 밀리지 않는다 (한도 10 → 80%인 8건까지 바로)."""
    lim = RateLimiter({"ORDER": 10})
    await lim.acquire("ORDER", 0)
    await asyncio.sleep(1.1)
    t0 = time.monotonic()
    await asyncio.gather(*[lim.acquire("ORDER", 0) for _ in range(6)])
    assert time.monotonic() - t0 < 0.3                        # 조금씩 내보내면 0.55초가 걸린다


def test_capacity_rules():
    assert BURST == 0.2
    assert _capacity(8.0) == 1.6 and _capacity(16.0) == 3.2
    assert _capacity(0.8) == 1.0 and _capacity(2.4) == 1.0    # 작은 한도는 한 번에 하나
    assert _capacity(8.0, "ORDER") == 8.0 and _capacity(4.0, "CONDITIONAL_ORDER") == 4.0
    assert _capacity(4.8, "ORDER_INFO") == 1.0                # 조회 성격은 조금씩


async def test_rate_change_keeps_capacity_rule():
    lim = RateLimiter({"G": 10, "ORDER": 10})
    b, o = lim._bucket("G"), lim._bucket("ORDER")
    assert b.capacity == 1.6 and o.capacity == 8.0
    lim.penalize("G", 0.5)                                    # 한도 초과 → 속도 15% 낮춤
    lim.penalize("ORDER", 0.5)
    assert abs(lim._bucket("G").capacity - 8.0 * 0.85 * 0.2) < 1e-6
    assert abs(lim._bucket("ORDER").capacity - 8.0 * 0.85) < 1e-6
    lim.observe_headers("G", {"X-RateLimit-Limit": "20"})     # 실제 한도를 배우면 그에 맞게
    assert abs(lim._bucket("G").rate - 20 * 0.8 * lim._factor("G")) < 1e-6
    assert abs(lim._bucket("G").capacity - lim._bucket("G").rate * 0.2) < 1e-6
