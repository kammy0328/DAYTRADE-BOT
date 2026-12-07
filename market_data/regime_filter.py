"""시장 상황 필터.

- 지수(KOSPI/KOSDAQ) 전일 대비 등락률이 임계치 이하이거나
  5분봉 20이평을 N봉 연속 하회하면 신규 매수 잠금(Hold).
- 종목별 단기 급락(수 초 내 -x%) 감지 시 해당 종목 신규 진입 보류(cooldown).
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from broker.base_client import BrokerError, MarketDataClient
from market_data.candle_builder import CandleBuilder, floor_time

log = logging.getLogger("regime")


@dataclass
class IndexState:
    symbol: str
    price: float = 0.0
    prev_close: float | None = None
    change: float = 0.0
    ma5: float | None = None
    below_count: int = 0
    bars5: list = field(default_factory=list)  # [(start, close)]


class RegimeFilter:
    def __init__(self, settings, md: MarketDataClient, candles: CandleBuilder, clock):
        self.s = settings
        self.r = settings.regime
        self.md = md
        self.candles = candles
        self.clock = clock
        self.indices = {sym: IndexState(sym) for sym in self.r.indices}
        self.lock_reason = ""
        self.symbol_cooldown: dict[str, datetime] = {}
        self._last_candle_sync: datetime | None = None

    @property
    def locked(self) -> bool:
        return self.r.enabled and bool(self.lock_reason)

    @property
    def proxy(self) -> bool:
        """미국은 토스 지수 API 가 없어 SPY·QQQ 같은 ETF 를 지수 대용으로 쓴다."""
        return self.s.market != "KR"

    async def _proxy_prices(self, syms: list[str]) -> dict[str, float]:
        out = {}
        for sym in syms:
            bars = await self.md.get_candles_1m(sym, 1)
            if bars:
                out[sym] = bars[-1]["c"]
        return out

    async def _proxy_prev_close(self, sym: str, now: datetime) -> float | None:
        cs = await self.md.get_daily_candles(sym, 3)
        prev = [c for c in cs if c["t"].astimezone(now.tzinfo).date() < now.date()]
        return prev[-1]["c"] if prev else None

    async def update(self) -> None:
        now = self.clock.now()
        syms = list(self.indices)
        try:
            prices = await (self._proxy_prices(syms) if self.proxy else self.md.get_index_prices(syms))
        except BrokerError as e:
            log.warning("지수 조회 실패: %s", e)
            return
        need_candles = self._last_candle_sync is None or now - self._last_candle_sync >= timedelta(seconds=60)
        for sym, st in self.indices.items():
            if sym in prices:
                st.price = prices[sym]
            if st.prev_close is None:
                try:
                    st.prev_close = await (self._proxy_prev_close(sym, now) if self.proxy
                                           else self.md.get_index_prev_close(sym))
                except BrokerError:
                    pass
            if st.prev_close:
                st.change = st.price / st.prev_close - 1.0
            if need_candles:
                try:
                    bars = await (self.md.get_candles_1m(sym, 200) if self.proxy
                                  else self.md.get_index_candles_1m(sym, 200))
                    self._rebuild_5m(st, bars, now)
                except BrokerError as e:
                    log.warning("지수 분봉 실패 %s: %s", sym, e)
        if need_candles:
            self._last_candle_sync = now
        self.lock_reason = self.evaluate()

    def _rebuild_5m(self, st: IndexState, bars: list[dict], now: datetime) -> None:
        agg: dict[datetime, float] = {}
        for b in bars:
            if b["t"].date() != now.date():
                continue
            agg[floor_time(b["t"], 5)] = b["c"]
        cur5 = floor_time(now, 5)
        closed = sorted((t, c) for t, c in agg.items() if t < cur5)
        st.bars5 = closed
        n = self.r.ma_period_5m
        closes = [c for _, c in closed]
        st.below_count = 0
        st.ma5 = None
        if len(closes) >= n:
            # 각 확정봉 시점의 MA 대비 위치를 뒤에서부터 연속 카운트
            for i in range(len(closes) - 1, n - 2, -1):
                ma = sum(closes[i - n + 1:i + 1]) / n
                if i == len(closes) - 1:
                    st.ma5 = ma
                if closes[i] < ma:
                    st.below_count += 1
                else:
                    break

    def evaluate(self) -> str:
        if not self.r.enabled:
            return ""
        for st in self.indices.values():
            if st.prev_close and st.change <= self.r.index_drop_lock:
                return f"{st.symbol} {st.change*100:+.2f}% 급락"
            if st.below_count >= self.r.below_ma_bars:
                return f"{st.symbol} 5분봉 {self.r.ma_period_5m}이평 {st.below_count}봉 하회"
        return ""

    # ------------------------------------------------------------------ 종목 급락
    def check_flash_drop(self, symbol: str) -> bool:
        now = self.clock.now()
        chg = self.candles.price_change_within(symbol, now, self.r.flash_window_s)
        if chg <= -self.r.flash_drop_pct:
            self.symbol_cooldown[symbol] = now + timedelta(seconds=self.r.flash_cooldown_s)
            return True
        return False

    def symbol_blocked(self, symbol: str) -> str:
        until = self.symbol_cooldown.get(symbol)
        if until and self.clock.now() < until:
            return "단기 급락 감지"
        return ""

    def to_dict(self) -> dict:
        return {
            "locked": self.locked, "reason": self.lock_reason, "enabled": self.r.enabled,
            "indices": [{"symbol": s.symbol, "price": s.price, "change": s.change, "ma5": s.ma5,
                         "below": s.below_count} for s in self.indices.values()],
        }
