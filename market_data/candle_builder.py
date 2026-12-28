"""실시간 체결 틱 → 1분/5분봉 집계, VWAP·RVOL·ATR 계산.

- 현재봉(미완성)과 확정봉을 구분한다. 새 분의 첫 틱이 오거나, 분 경계 + grace 초가 지나면 확정.
- 장중 구독을 시작한 종목은 REST 분봉으로 오늘 데이터를 먼저 채운다(seed).
- RVOL = 오늘 누적 거래량 / 과거 N일 '같은 시각까지' 누적 거래량 평균.
"""
from __future__ import annotations

from collections import defaultdict, deque
from datetime import datetime, timedelta
from typing import Callable

from core.models import Candle, Tick


def floor_time(ts: datetime, minutes: int) -> datetime:
    base = ts.replace(second=0, microsecond=0)
    if minutes <= 1:
        return base
    total = base.hour * 60 + base.minute
    return base.replace(hour=(total - total % minutes) // 60, minute=(total - total % minutes) % 60)


class SymbolSeries:
    def __init__(self, symbol: str, max_bars: int = 400):
        self.symbol = symbol
        self.bars1: deque[Candle] = deque(maxlen=max_bars)
        self.bars5: deque[Candle] = deque(maxlen=max_bars)
        self.cur1: Candle | None = None
        self.cur5: Candle | None = None
        self.cum_vol = 0.0
        self.cum_amt = 0.0
        self.last_price = 0.0
        self.last_tick_ts: datetime | None = None
        self.last_tick_mono = 0.0
        self.day_high = 0.0
        self.day_low = 0.0
        self.recent: deque[tuple[datetime, float]] = deque(maxlen=600)  # 급락 감지용
        self.hist_cum: dict[int, float] = {}  # minute_of_day -> 과거 평균 누적 거래량
        self.seeded = False
        self.daily_atr: float | None = None   # 일봉 ATR(14) — ORB 손절폭 기준
        self.prev_close: float | None = None  # 전일 종가 (시초 갭 계산)
        self.prev_change: float | None = None  # 전일 등락률 (전일 급등주 필터)
        self.or_high: float | None = None     # 시초 구간(Opening Range) 고가/저가
        self.or_low: float | None = None
        self.or_state = ""                    # "" 미판정 | armed | skip | done
        self.ema9: float | None = None        # 확정 1분봉 종가 EMA
        self.ema20: float | None = None
        self._last_dir = 0                    # 틱 규칙: 직전 가격 변화 방향
        # 12-29: 미국은 실시간 체결이 전체 거래량의 6~37% 만 와서 RVOL 이 장 내내 낮게 나왔다 (리플레이는 분봉 = 전체 거래량).
        # 순위의 하루 누적 거래량(전체)으로 정규장 누적 거래량을 맞춘다. 맞춘 값이 없으면 예전처럼 cum_vol 을 쓴다.
        self.vol_anchor: tuple | None = None  # (날짜, 기준점의 순위 하루 거래량, 기준점의 정규장 봉 거래량)
        self.ext_vol: float | None = None     # 마지막 스캔 때 맞춘 정규장 누적 거래량
        self.ext_cum_at = 0.0                 # 그때의 cum_vol (그 뒤 실시간 체결분을 더하려고)

    def note_day_volume(self, now: datetime, day_vol: float, open_at: datetime) -> None:
        """순위의 하루 누적 거래량(프리마켓 포함, 전체 거래량)을 받아 정규장 누적 거래량을 맞춘다.

        장 시작 뒤 처음 불릴 때 '정규장 봉 거래량'과 '순위 거래량'을 기준점으로 잡고, 그 뒤로는 순위 거래량이 늘어난 만큼 더한다.
        기준점의 정규장 봉은 시드(REST 분봉 = 전체 거래량)라 정확하고, 장 시작 직후 첫 스캔이면 실시간 체결이 1분 남짓 섞일 뿐이다.
        프리마켓 거래량은 빠진다 (리플레이도 정규장 봉만 쓴다)."""
        if now < open_at or not day_vol or day_vol <= 0:
            return
        if self.vol_anchor is None or self.vol_anchor[0] != now.date():
            reg = sum(b.volume for b in self.bars1 if b.start >= open_at)
            c = self.cur1
            if c is not None and c.start >= open_at:
                reg += c.volume
            self.vol_anchor = (now.date(), float(day_vol), reg)
        _, r0, c0 = self.vol_anchor
        if day_vol < r0:
            return                             # 순위 값이 잠깐 뒤로 간 경우: 지난 값 유지
        self.ext_vol = c0 + (float(day_vol) - r0)
        self.ext_cum_at = self.cum_vol

    @property
    def vwap(self) -> float:
        return self.cum_amt / self.cum_vol if self.cum_vol > 0 else self.last_price

    def rvol(self, now: datetime) -> float | None:
        if not self.hist_cum:
            return None
        mod = now.hour * 60 + now.minute
        keys = [k for k in self.hist_cum if k <= mod]
        if not keys:
            return None
        base = self.hist_cum[max(keys)]
        cum = self.cum_vol
        if self.ext_vol is not None and self.vol_anchor is not None and self.vol_anchor[0] == now.date():
            cum = self.ext_vol + max(0.0, self.cum_vol - self.ext_cum_at)   # 마지막 스캔 뒤 실시간분은 그대로 더한다
        return cum / base if base > 0 else None

    def today_open(self, now: datetime, open_hm: str) -> float | None:
        """오늘 정규장 첫 1분봉 시가 (아직 없으면 None)."""
        h, m = (int(x) for x in open_hm.split(":"))
        o = now.replace(hour=h, minute=m, second=0, microsecond=0)
        for b in self.bars1:
            if b.start >= o and b.start.date() == now.date():
                return b.open
        c = self.cur1
        if c is not None and c.start >= o and c.start.date() == now.date():
            return c.open
        return None

    def day_gate(self, now: datetime, open_hm: str, min_gap: float, prev_min: float) -> str:
        """급등주 필터: 통과하면 '', 아니면 이유. 기준 값이 없으면(전일 종가 모름) 사지 않는다."""
        if prev_min > 0:
            if self.prev_change is None:
                return "전일 등락률 모름"
            if self.prev_change < prev_min:
                return f"전일 {self.prev_change * 100:+.1f}% < {prev_min * 100:.0f}%"
        if min_gap > 0:
            op = self.today_open(now, open_hm)
            if not self.prev_close or op is None:
                return "시초 갭 모름"
            g = op / self.prev_close - 1
            if g < min_gap:
                return f"시초 갭 {g * 100:+.1f}% < {min_gap * 100:.0f}%"
        return ""

    def closed1(self, n: int) -> list[Candle]:
        return list(self.bars1)[-n:] if n > 0 else []

    def highest_high(self, n: int) -> float:
        bars = self.closed1(n)
        return max((b.high for b in bars), default=0.0)

    def lowest_low(self, n: int) -> float:
        bars = self.closed1(n)
        return min((b.low for b in bars), default=0.0)

    def avg_volume(self, n: int) -> float:
        bars = self.closed1(n)
        return sum(b.volume for b in bars) / len(bars) if bars else 0.0

    def atr(self, n: int = 14) -> float | None:
        bars = list(self.bars1)
        if len(bars) < 2:
            return None
        trs = []
        for prev, b in zip(bars[-n - 1:-1], bars[-n:]):
            trs.append(max(b.high - b.low, abs(b.high - prev.close), abs(b.low - prev.close)))
        return sum(trs) / len(trs) if trs else None

    def ma_close_5m(self, n: int) -> float | None:
        bars = list(self.bars5)[-n:]
        if len(bars) < n:
            return None
        return sum(b.close for b in bars) / n


def _update_ema(s: "SymbolSeries", close: float) -> None:
    if s.ema9 is None:
        s.ema9 = s.ema20 = close
        return
    s.ema9 += (close - s.ema9) * (2 / 10)
    s.ema20 += (close - s.ema20) * (2 / 21)


class CandleBuilder:
    def __init__(self, grace_s: float = 2.0):
        self.series: dict[str, SymbolSeries] = {}
        self.grace_s = grace_s
        self.on_close: list[Callable[[str, Candle], None]] = []  # 1분봉 확정 콜백
        self.on_close5: list[Callable[[str, Candle], None]] = []

    def get(self, symbol: str) -> SymbolSeries:
        s = self.series.get(symbol)
        if s is None:
            s = self.series[symbol] = SymbolSeries(symbol)
        return s

    def drop(self, symbol: str) -> None:
        self.series.pop(symbol, None)

    # ------------------------------------------------------------------ seed
    def seed_today(self, symbol: str, bars: list[dict], now: datetime) -> None:
        """REST 1분봉(오래된 순)으로 오늘 누적 상태를 채운다. 현재 진행 중인 분은 제외."""
        s = self.get(symbol)
        if s.seeded:
            return
        cur_min = floor_time(now, 1)
        s.bars1.clear()
        s.bars5.clear()
        s.ema9 = s.ema20 = None
        s.cum_vol = s.cum_amt = 0.0
        b5: Candle | None = None
        for b in bars:
            t = b["t"]
            if t.date() != now.date() or t >= cur_min:
                continue
            c = Candle(symbol, t, 1, b["o"], b["h"], b["l"], b["c"], b["v"], b["v"] * (b["h"] + b["l"] + b["c"]) / 3, True)
            s.bars1.append(c)
            _update_ema(s, c.close)
            s.cum_vol += c.volume
            s.cum_amt += c.amount
            s.last_price = c.close
            s.day_high = max(s.day_high, c.high) if s.day_high else c.high
            s.day_low = min(s.day_low, c.low) if s.day_low else c.low
            st5 = floor_time(t, 5)
            if b5 is None or b5.start != st5:
                if b5 is not None:
                    b5.closed = True
                    s.bars5.append(b5)
                b5 = Candle(symbol, st5, 5, c.open, c.high, c.low, c.close, c.volume, c.amount)
            else:
                b5.high, b5.low, b5.close = max(b5.high, c.high), min(b5.low, c.low), c.close
                b5.volume += c.volume
                b5.amount += c.amount
        if b5 is not None:
            if floor_time(now, 5) == b5.start:
                s.cur5 = b5
            else:
                b5.closed = True
                s.bars5.append(b5)
        s.seeded = True

    def set_history_profile(self, symbol: str, days: list[list[dict]]) -> None:
        """과거 N일 1분봉 목록 → 분(minute_of_day)별 평균 누적 거래량."""
        acc: dict[int, list[float]] = defaultdict(list)
        for bars in days:
            cum = 0.0
            for b in sorted(bars, key=lambda x: x["t"]):
                cum += b["v"]
                acc[b["t"].hour * 60 + b["t"].minute].append(cum)
        s = self.get(symbol)
        s.hist_cum = {k: sum(v) / len(v) for k, v in acc.items() if v}

    # ------------------------------------------------------------------ live
    def on_tick(self, t: Tick, mono: float = 0.0) -> None:
        s = self.get(t.symbol)
        ts = t.ts
        m1 = floor_time(ts, 1)
        m5 = floor_time(ts, 5)
        if s.cur1 is not None and m1 > s.cur1.start:
            self._close1(s)
        if s.cur5 is not None and m5 > s.cur5.start:
            self._close5(s)
        p, v = t.price, t.volume
        # 틱 규칙: 직전가보다 높으면 매수 체결, 낮으면 매도 체결, 같으면 직전 방향 유지
        if s.last_price:
            if p > s.last_price:
                s._last_dir = 1
            elif p < s.last_price:
                s._last_dir = -1
        if s.cur1 is None:
            s.cur1 = Candle(t.symbol, m1, 1, p, p, p, p)
        if s.cur5 is None:
            s.cur5 = Candle(t.symbol, m5, 5, p, p, p, p)
        for c in (s.cur1, s.cur5):
            c.high = max(c.high, p)
            c.low = min(c.low, p)
            c.close = p
            c.volume += v
            c.amount += p * v
            if s._last_dir > 0:
                c.up_vol += v
            elif s._last_dir < 0:
                c.down_vol += v
        s.cum_vol += v
        s.cum_amt += p * v
        s.last_price = p
        s.last_tick_ts = ts
        s.last_tick_mono = mono
        s.day_high = max(s.day_high, p) if s.day_high else p
        s.day_low = min(s.day_low, p) if s.day_low else p
        s.recent.append((ts, p))

    def on_timer(self, now: datetime) -> None:
        """틱이 없어도 분 경계 + grace 가 지나면 봉 확정."""
        for s in self.series.values():
            if s.cur1 is not None and now >= s.cur1.start + timedelta(minutes=1, seconds=self.grace_s):
                self._close1(s)
            if s.cur5 is not None and now >= s.cur5.start + timedelta(minutes=5, seconds=self.grace_s):
                self._close5(s)

    def _close1(self, s: SymbolSeries) -> None:
        c = s.cur1
        s.cur1 = None
        if c is None:
            return
        c.closed = True
        s.bars1.append(c)
        _update_ema(s, c.close)
        for cb in self.on_close:
            cb(s.symbol, c)

    def _close5(self, s: SymbolSeries) -> None:
        c = s.cur5
        s.cur5 = None
        if c is None:
            return
        c.closed = True
        s.bars5.append(c)
        for cb in self.on_close5:
            cb(s.symbol, c)

    def price_change_within(self, symbol: str, now: datetime, seconds: float) -> float:
        """최근 seconds 동안 최고가 대비 현재가 변화율 (음수면 하락)."""
        s = self.series.get(symbol)
        if not s or not s.recent:
            return 0.0
        cutoff = now - timedelta(seconds=seconds)
        window = [p for ts, p in s.recent if ts >= cutoff]
        if not window:
            return 0.0
        hi = max(window)
        return s.last_price / hi - 1.0 if hi else 0.0

    def chart_payload(self, symbol: str, n: int = 240) -> dict:
        s = self.series.get(symbol)
        if not s:
            return {"symbol": symbol, "bars": [], "vwap": None}
        allb = list(s.bars1) + ([s.cur1] if s.cur1 else [])
        cv = ca = 0.0
        bars = []
        for b in allb:
            cv += b.volume
            ca += b.amount
            d = b.to_dict()
            d["vw"] = (ca / cv) if cv else b.close
            bars.append(d)
        return {"symbol": symbol, "bars": bars[-n:], "vwap": s.vwap}
