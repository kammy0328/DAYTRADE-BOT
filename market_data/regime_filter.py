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
from core.repeat_log import RepeatWarn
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
    above_count: int = 0           # 5분봉 종가가 20이평 위에 연속으로 머문 봉 수 (상승장 판단)
    bars5: list = field(default_factory=list)  # [(start, close)]
    pc_day: object = None          # prev_close 가 유효한 날짜 (날이 바뀌면 다시 조회)
    has_today: bool = False        # 오늘 분봉이 있는지 (장 시작 전·휴장일엔 False)
    # 화면 표시용 (장 밖: 마지막 거래일 종가 vs 그 전날 종가)
    d_price: float = 0.0
    d_prev: float | None = None
    d_spark: list = field(default_factory=list)
    d_day: str = ""
    spark1: list = field(default_factory=list)   # 오늘 1분봉 종가 (지수 카드 그래프)
    bars1: list = field(default_factory=list)    # 오늘 1분봉 원본 (리플레이용으로 캐시에 쌓는다)


NAMES = {"KOSPI": "코스피", "KOSDAQ": "코스닥", "SPY": "S&P 500", "QQQ": "나스닥 100"}


class RegimeFilter:
    def __init__(self, settings, md: MarketDataClient, candles: CandleBuilder, clock):
        self.s = settings
        self.r = settings.regime
        self.md = md
        self.candles = candles
        self.clock = clock
        self.indices = {sym: IndexState(sym) for sym in self.r.indices}
        self.lock_reason = ""
        self._locked_at: datetime | None = None
        self.symbol_cooldown: dict[str, datetime] = {}
        self._last_candle_sync: datetime | None = None
        self._last_display: datetime | None = None
        self._warn = RepeatWarn(log)       # 12-23: 허용 IP 차단 중 같은 실패가 몇 초마다 찍혔다
        # 12-24: 화면 카드용 '지수 표시값 조회 실패'(INFO)는 위에서 빠져 차단 5시간 동안 960줄. 화면용이라 30분에 한 번만
        self._disp_warn = RepeatWarn(log, every_s=1800.0, level=logging.INFO)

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
            self._warn.warn("index", "지수 조회 실패: %s", e)
            return
        self._warn.ok("index")
        need_candles = self._last_candle_sync is None or now - self._last_candle_sync >= timedelta(seconds=60)
        for sym, st in self.indices.items():
            if sym in prices:
                st.price = prices[sym]
            if st.pc_day != now.date():          # 날이 바뀌면 전일 종가를 다시 받는다
                st.prev_close = None
            if st.prev_close is None:
                try:
                    st.prev_close = await (self._proxy_prev_close(sym, now) if self.proxy
                                           else self.md.get_index_prev_close(sym))
                except BrokerError:
                    pass
                if st.prev_close:
                    st.pc_day = now.date()
            if st.prev_close and st.price > 0:      # 가격을 아직 못 받았으면 등락률을 계산하지 않는다 (0 → -100% 오판 방지)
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
        reason = self.evaluate()
        hold = int(getattr(self.r, "min_lock_s", 0) or 0)
        if reason and not self.lock_reason:
            self._locked_at = now
        elif not reason and self.lock_reason and hold and self._locked_at is not None \
                and (now - self._locked_at).total_seconds() < hold:
            reason = self.lock_reason                 # 잠긴 지 얼마 안 됐으면 유지 (잠김·해제가 1분마다 바뀌지 않게)
        self.lock_reason = reason

    def _rebuild_5m(self, st: IndexState, bars: list[dict], now: datetime) -> None:
        agg: dict[datetime, float] = {}
        ones = []
        tfn = getattr(self.s, "t", None)
        open_t = tfn("market_open") if getattr(self.r, "rth_only", False) and callable(tfn) else None
        for b in sorted(bars, key=lambda b: b["t"]):
            if b["t"].date() != now.date():
                continue
            ones.append(b["c"])
            if open_t is not None and b["t"].time() < open_t:
                continue                                # 프리마켓 봉은 5분봉 이평 계산에서 뺀다 (그래프에는 남김)
            agg[floor_time(b["t"], 5)] = b["c"]
        st.spark1 = ones[-200:]
        st.bars1 = [b for b in bars if b["t"].date() == now.date()]
        cur5 = floor_time(now, 5)
        closed = sorted((t, c) for t, c in agg.items() if t < cur5)
        st.has_today = bool(agg)
        st.bars5 = closed
        n = self.r.ma_period_5m
        closes = [c for _, c in closed]
        st.below_count = 0
        st.above_count = 0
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
            for i in range(len(closes) - 1, n - 2, -1):
                ma = sum(closes[i - n + 1:i + 1]) / n
                if closes[i] > ma:
                    st.above_count += 1
                else:
                    break

    def evaluate(self) -> str:
        if not self.r.enabled:
            return ""
        for st in self.indices.values():
            if st.prev_close and st.price > 0 and st.change <= self.r.index_drop_lock:
                return f"{st.symbol} {st.change*100:+.2f}% 급락"
            if st.below_count >= self.r.below_ma_bars:
                return f"{st.symbol} 5분봉 {self.r.ma_period_5m}이평 {st.below_count}봉 하회"
        return ""

    def intraday_vol(self, n: int = 30) -> float | None:
        """지수(또는 대용 ETF) 1분 종가 수익률의 표준편차, 최근 n분 중 가장 큰 지수 값. 자료가 모자라면 None."""
        import math
        best = None
        for st in self.indices.values():
            px = [p for p in (st.spark1 or [])[-(n + 1):] if p and p > 0]
            if len(px) < 11:
                continue
            r = [math.log(b / a) for a, b in zip(px, px[1:])]
            m = sum(r) / len(r)
            v = (sum((x - m) ** 2 for x in r) / max(1, len(r) - 1)) ** 0.5
            best = v if best is None else max(best, v)
        return best

    def strong(self) -> str:
        """상승장: 지수가 모두 당일 bull_min_up 이상 오르고 5분봉이 20이평 위에 bull_above_bars 봉 넘게 머묾. 아니면 빈 문자열."""
        r = self.r
        if not r.enabled or self.lock_reason:
            return ""
        sts = [st for st in self.indices.values() if st.prev_close and st.price]
        if not sts or any(st.change < r.bull_min_up or st.above_count < r.bull_above_bars for st in sts):
            return ""
        return " · ".join(f"{NAMES.get(st.symbol, st.symbol)} {st.change * 100:+.1f}%" for st in sts) + " · 20이평 위"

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

    # ------------------------------------------------------------------ 화면 표시 (장 밖)
    async def refresh_display(self, force: bool = False) -> None:
        """장이 열리지 않은 동안 지수 카드에 보여줄 값: 마지막 거래일 종가·등락과 그날 흐름.
        매매 판단(lock)에는 쓰지 않는다. 5분에 한 번만 조회."""
        now = self.clock.now()
        if not force and self._last_display and now - self._last_display < timedelta(minutes=5):
            return
        self._last_display = now
        for sym, st in self.indices.items():
            try:
                cs = await self.md.get_daily_candles(sym, 3) if self.proxy else await self._index_daily(sym)
                cs = sorted(cs or [], key=lambda c: c["t"])
                if len(cs) < 2:
                    continue
                last, ref = cs[-1], cs[-2]
                st.d_price, st.d_prev = float(last["c"]), float(ref["c"])
                day = last["t"].astimezone(now.tzinfo).date() if last["t"].tzinfo else last["t"].date()
                st.d_day = day.isoformat()
                bars = await (self.md.get_candles_1m(sym, 200) if self.proxy
                              else self.md.get_index_candles_1m(sym, 200))
                agg: dict[datetime, float] = {}
                for b in sorted(bars or [], key=lambda b: b["t"]):
                    t = b["t"].astimezone(now.tzinfo) if b["t"].tzinfo else b["t"]
                    if t.date() == day:
                        agg[t] = b["c"]
                st.d_spark = [round(c, 4) for _, c in sorted(agg.items())][-200:]
                self._disp_warn.ok(sym)
            except BrokerError as e:
                self._disp_warn.warn(sym, "지수 표시값 조회 실패 %s: %s", sym, e)
            except Exception as e:                 # 화면용이라 매매에는 영향 없게
                log.debug("지수 표시값 오류 %s: %r", sym, e)

    async def _index_daily(self, sym: str) -> list[dict]:
        fn = getattr(self.md, "get_index_daily", None)
        return await fn(sym, 3) if fn else []

    @property
    def need_display(self) -> bool:
        return any(not st.has_today or not st.prev_close for st in self.indices.values())

    def _card(self, st: IndexState) -> dict:
        live = st.has_today and st.price > 0 and bool(st.prev_close)
        if live:
            price, prev = st.price, st.prev_close
            spark = (st.spark1 or [c for _, c in st.bars5]) + [st.price]
        else:
            price, prev, spark = st.d_price, st.d_prev, st.d_spark
        chg = (price / prev - 1.0) if price and prev else None
        return {"symbol": st.symbol, "name": NAMES.get(st.symbol, st.symbol), "etf": self.proxy,
                "price": price or None, "prev": prev, "diff": (price - prev) if price and prev else None,
                "chg": chg, "spark": spark[-200:], "live": live, "day": "" if live else st.d_day}

    def to_dict(self) -> dict:
        return {
            "locked": self.locked, "reason": self.lock_reason, "enabled": self.r.enabled,
            "indices": [{"symbol": s.symbol, "price": s.price, "change": s.change, "ma5": s.ma5,
                         "below": s.below_count} for s in self.indices.values()],
            "cards": [self._card(s) for s in self.indices.values()],
        }
