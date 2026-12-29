"""유니버스 스캐너.

15~30초 주기로 거래대금 상위 종목을 받아 1차(정적)·2차(동적) 필터와 스코어링을 거쳐
WebSocket 구독 슬롯(기본 20)에 유동성·변동성 종목만 유지한다. 보유 종목은 항상 구독 유지.
"""
from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from broker.base_client import BrokerError, MarketDataClient, StockInfo
from core.market import market_of, sec_of
from core.repeat_log import RepeatWarn
from market_data.candle_builder import CandleBuilder

log = logging.getLogger("scanner")

BLOCK_WARNINGS = {"LIQUIDATION_TRADING", "OVERHEATED", "INVESTMENT_WARNING", "INVESTMENT_RISK", "STOCK_WARRANTS"}
VI_WARNINGS = {"VI_STATIC", "VI_DYNAMIC", "VI_STATIC_AND_DYNAMIC"}


@dataclass
class WatchItem:
    symbol: str
    name: str
    price: float
    change: float
    amount: float
    rank: int
    score: float = 0.0
    rvol: float | None = None
    vwap: float | None = None
    blocked: str = ""          # 진입 차단 사유 (구독은 유지)
    held: bool = False
    added_at: datetime | None = None

    def to_dict(self) -> dict:
        return {"symbol": self.symbol, "name": self.name, "price": self.price, "change": self.change,
                "amount": self.amount, "rank": self.rank, "score": round(self.score, 2), "rvol": self.rvol,
                "vwap": self.vwap, "blocked": self.blocked, "held": self.held}


@dataclass
class _WarnCache:
    types: set = field(default_factory=set)
    fetched: datetime | None = None
    vi_seen: datetime | None = None


def static_reject(info: StockInfo | None, price: float, amount: float, sc) -> str:
    """1차 정적 필터. 통과면 빈 문자열."""
    if info is None:
        return "종목정보 없음"
    if info.status != "ACTIVE":
        return "비활성"
    if info.suspended:
        return "거래정지"
    if info.liquidation:
        return "정리매매"
    if "스팩" in info.name or "SPAC" in info.name.upper() or \
            (market_of(info.symbol) == "US" and "ACQUISITION" in info.name.upper()):
        return "스팩"
    if info.security_type in ("ETF", "ETN"):
        if not sc.allow_etf:
            return "ETF/ETN"
    elif info.security_type != "STOCK":
        return info.security_type
    if not info.is_common and not sc.allow_preferred:
        return "우선주"
    if price < sc.min_price:
        return "저가주"
    if sc.max_price and price > sc.max_price:
        return "가격대 밖"
    if amount < sc.min_trading_amount:
        return "거래대금 미달"
    if info.symbol in sc.exclude_symbols:
        return "제외 목록"
    return ""


def amount_recent(ser, n: int = 5) -> float:
    """최근 n개 1분봉 거래대금 합 (단기 수급). 봉에 거래대금이 없으면 거래량 × 종가로."""
    tot = 0.0
    for b in ser.closed1(n):
        tot += b.amount if b.amount else b.volume * b.close
    return tot


def daily_atr(daily: list[dict], n: int = 14) -> float | None:
    """일봉 ATR(n). 과거 일봉(오늘 제외)이 3개 미만이면 None."""
    rows = [d for d in daily if d.get("h") and d.get("l")]
    if len(rows) < 3:
        return None
    trs = []
    for prev, d in zip(rows, rows[1:]):
        trs.append(max(d["h"] - d["l"], abs(d["h"] - prev["c"]), abs(d["l"] - prev["c"])))
    trs = trs[-n:]
    return sum(trs) / len(trs) if trs else None


class Scanner:
    def __init__(self, settings, md: MarketDataClient, candles: CandleBuilder, clock, db=None, events=None):
        self.cap_stats: dict = {}
        self.s = settings
        self.sc = settings.scanner
        self.md = md
        self.candles = candles
        self.clock = clock
        self.db = db
        self.events = events
        self.info: dict[str, StockInfo] = {}
        self.watch: dict[str, WatchItem] = {}
        self.held: set[str] = set()
        self.warn: dict[str, _WarnCache] = {}
        self.auto_block: dict[str, str] = {}      # 자주 진 종목 (엔진이 매일 정함): 종목 → 이유
        self._prep_tasks: dict[str, asyncio.Task] = {}
        self._hist: dict[str, tuple] = {}      # symbol -> (date, 분별 평균 누적거래량) — 재편입 시 재조회 방지
        self._dropped_at: dict[str, datetime] = {}
        self._prep_sem = asyncio.Semaphore(3)
        self.last_scan: datetime | None = None
        self.on_watch_changed = None  # async callback(list[str])
        self.forced = None            # callable → 필터와 상관없이 감시할 종목 (하락장 인버스 ETF)
        self.price_cap = None         # callable → 살 수 있는 1주 가격 상한 (운용 금액이 작을 때 비싼 종목 제외)

    # ------------------------------------------------------------------ 조회
    def name(self, symbol: str) -> str:
        i = self.info.get(symbol)
        return i.name if i else symbol

    def en_name(self, symbol: str) -> str:
        i = self.info.get(symbol)
        return (getattr(i, "en_name", "") or "") if i else ""

    def security_type(self, symbol: str) -> str:
        i = self.info.get(symbol)
        return sec_of(symbol, i.security_type if i else "STOCK")

    def subscriptions(self) -> list[str]:
        return list(dict.fromkeys(list(self.held) + list(self.watch.keys())))

    def entry_block_reason(self, symbol: str, now: datetime) -> str:
        w = self.watch.get(symbol)
        if w is None:
            return "감시 목록 아님"
        if w.blocked:
            return w.blocked
        if symbol in self.auto_block:
            return self.auto_block[symbol]
        wc = self.warn.get(symbol)
        if wc:
            if wc.types & VI_WARNINGS:
                return "VI 발동"
            if wc.vi_seen and now - wc.vi_seen < timedelta(seconds=self.sc.vi_cooldown_s):
                return "VI 해제 직후"
            if wc.types & BLOCK_WARNINGS:
                return "투자유의"
        return ""

    async def refresh_warnings(self, symbol: str, force: bool = False) -> set:
        now = self.clock.now()
        wc = self.warn.setdefault(symbol, _WarnCache())
        if not force and wc.fetched and now - wc.fetched < timedelta(seconds=45):
            return wc.types
        try:
            ws = await self.md.get_warnings(symbol)
        except BrokerError as e:
            log.warning("warnings %s 실패: %s", symbol, e)
            return wc.types
        types = {w.type for w in ws}
        if types & VI_WARNINGS:
            wc.vi_seen = now
        wc.types = types
        wc.fetched = now
        return types

    @property
    def _warn(self) -> RepeatWarn:
        """12-23: 허용 IP 차단 중 랭킹 실패가 몇 초마다 찍혔다. 같은 실패는 10분에 한 번만 남긴다."""
        rw = self.__dict__.get("_repeat_warn")
        if rw is None:
            rw = self.__dict__["_repeat_warn"] = RepeatWarn(log)
        return rw

    # ------------------------------------------------------------------ 스캔
    async def scan(self) -> list[WatchItem]:
        now = self.clock.now()
        ranks, seen = [], set()
        for i, kind in enumerate(self.sc.ranking_kinds or ["MARKET_TRADING_AMOUNT"]):
            try:
                got = await self.md.get_rankings(kind, 100, True, market=self.s.market)
            except BrokerError as e:
                self._warn.warn(f"rank:{kind}", "랭킹 조회 실패(%s): %s", kind, e)   # 같은 실패는 10분에 한 번만
                if i == 0:
                    return list(self.watch.values())
                continue
            self._warn.ok(f"rank:{kind}")
            for r in got:
                if r.symbol not in seen:
                    seen.add(r.symbol)
                    if i:
                        r.rank += 100 * i          # 보조 순위에서 온 종목은 뒤 순위로
                    ranks.append(r)
        unknown = [r.symbol for r in ranks if r.symbol not in self.info]
        if unknown:
            try:
                self.info.update(await self.md.get_stocks(unknown))
            except BrokerError as e:
                log.warning("종목정보 조회 실패: %s", e)
            self._mark_tax_exempt()
        cands: list[WatchItem] = []
        cap = self.price_cap() if self.price_cap else None
        pool: list[float] = []                      # 등락률 조건까지 통과한 후보의 가격 (운용 금액으로 몇 개나 살 수 있는지 안내용)
        forced_set = set(self.forced() or []) if self.forced else set()
        stats: dict[str, int] = {}
        tvp = getattr(self.md, "tick_volume_partial", None)
        partial_ticks = bool(tvp(self.s.market)) if callable(tvp) else False
        open_at = None
        if partial_ticks:
            oh, om = (int(x) for x in self.s.profile.open_hm.split(":"))
            open_at = now.replace(hour=oh, minute=om, second=0, microsecond=0)
        for r in ranks:
            info = self.info.get(r.symbol)
            rj = static_reject(info, r.last_price, r.amount, self.sc)
            if rj:
                stats[rj] = stats.get(rj, 0) + 1
                continue
            stats["가격·거래대금 통과"] = stats.get("가격·거래대금 통과", 0) + 1
            if not self.sc.change_min <= r.change_rate <= self.sc.change_max:
                stats["등락률 범위 밖"] = stats.get("등락률 범위 밖", 0) + 1
            if self.sc.change_min <= r.change_rate <= self.sc.change_max and r.symbol not in forced_set:
                pool.append(r.last_price)
            if cap and r.last_price > cap and r.symbol not in self.held:
                continue                      # 1주도 살 수 없는 가격: 감시 자리를 쓰지 않는다
            ser = self.candles.series.get(r.symbol)
            w = WatchItem(r.symbol, info.name, r.last_price, r.change_rate, r.amount, r.rank)
            if ser is not None and ser.seeded:
                if partial_ticks and r.volume:
                    ser.note_day_volume(now, r.volume, open_at)   # 12-29: 미국 실시간 체결은 일부만 온다 → 순위 거래량으로 맞춤
                w.rvol = ser.rvol(now)
                w.vwap = ser.vwap
            reason = ""
            if r.change_rate >= self.sc.overheat_block:
                reason = "상한가 근접"
            elif r.change_rate < self.sc.change_min or r.change_rate > self.sc.change_max:
                # 이미 감시 중이면 범위를 약간 벗어나도 잠시 유지 (구독 교체 잦음 방지)
                near = self.sc.change_min - 0.01 <= r.change_rate <= self.sc.change_max + 0.03
                if r.symbol not in self.held and not (r.symbol in self.watch and near):
                    continue
                reason = "등락률 범위 밖"
            if not reason and ser is not None and ser.seeded:
                if w.rvol is not None and w.rvol < self.sc.min_rvol:
                    reason = "RVOL 부족"
                spike = self._recent_spike(r.symbol, now)
                if spike >= self.sc.spike_block_pct:
                    reason = "직전 급등 스파이크"
                elif self.sc.min_amt5m and amount_recent(ser, 5) < self.sc.min_amt5m:
                    reason = "최근 5분 거래대금 부족"
            w.blocked = reason
            w.score = self._score(w)
            cands.append(w)

        self.cap_stats = {"prices": sorted(pool), "cap": cap, "at": now.isoformat()}
        self.scan_stats = {"seen": len(ranks), "why": stats, "at": now.isoformat()}   # 감시 종목이 없을 때 이유 설명용
        cands.sort(key=lambda w: (w.blocked != "", -w.score))
        slots = self.sc.watch_slots
        chosen: dict[str, WatchItem] = {}
        # 보유 종목 우선
        for sym in self.held:
            w = next((c for c in cands if c.symbol == sym), None) or self.watch.get(sym) or \
                WatchItem(sym, self.name(sym), 0, 0, 0, 0)
            w.held = True
            chosen[sym] = w
        # 하락장 인버스 ETF: 일반 필터(ETF 제외·등락률·RVOL)와 상관없이 감시
        forced = list(self.forced() or []) if self.forced else []
        missing = [s for s in forced if s not in self.info]
        if missing:
            try:
                self.info.update(await self.md.get_stocks(missing))
            except BrokerError as e:
                log.warning("종목정보 조회 실패: %s", e)
            self._mark_tax_exempt()
        for sym in forced:
            if sym in chosen:
                continue
            w = next((c for c in cands if c.symbol == sym), None)
            if w is None:
                r = next((r for r in ranks if r.symbol == sym), None)
                ser = self.candles.series.get(sym)
                px = r.last_price if r else (ser.last_price if ser is not None and getattr(ser, "last_price", None) else 0.0)
                w = WatchItem(sym, self.name(sym), px, r.change_rate if r else 0.0, r.amount if r else 0.0,
                              r.rank if r else 999)
                if ser is not None and ser.seeded:
                    w.rvol, w.vwap = ser.rvol(now), ser.vwap
            w.blocked = ""
            chosen[sym] = w
        nfix = len(chosen)
        # 기존 멤버 유지(히스테리시스): 상위 slots×2 안에 있으면 유지 → 구독 교체·재조회 최소화
        top_keep = {c.symbol for c in cands[:slots * 2]}
        for sym in list(self.watch):
            if len(chosen) >= slots + nfix:
                break
            if sym in top_keep and sym not in chosen:
                chosen[sym] = next(c for c in cands if c.symbol == sym)
        for c in cands:
            if len(chosen) >= slots + nfix:
                break
            chosen.setdefault(c.symbol, c)

        added = [s for s in chosen if s not in self.watch]
        removed = [s for s in self.watch if s not in chosen]
        for s in added:
            chosen[s].added_at = now
        for s in chosen:
            if s in self.watch and self.watch[s].added_at:
                chosen[s].added_at = self.watch[s].added_at
        self.watch = chosen
        self.last_scan = now
        for s in removed:
            # 봉 데이터는 바로 지우지 않는다. 곧 재편입되면 그대로 이어 쓰고, 오래 빠져 있었으면 prepare 에서 다시 시드
            self._dropped_at[s] = now
            if self.db:
                self.db.log_scanner(now, s, "OUT", 0.0)
        for s in added:
            if self.db:
                self.db.log_scanner(now, s, "IN", chosen[s].score, chosen[s].to_dict())
            self._schedule_prep(s)
        if (added or removed) and self.on_watch_changed:
            await self.on_watch_changed(self.subscriptions())
        if self.events and (added or removed):
            names = ", ".join(self.name(s) for s in added[:4])
            msg = f"감시 종목 교체: +{len(added)} −{len(removed)}" + (f" ({names})" if names else "")
            self.events.publish("log", {"ts": now.isoformat(), "level": "info", "cat": "scanner", "msg": msg})
        # 상위 감시종목 경고 정보 주기 갱신 (레이트 고려해 일부만)
        for sym in [s for s in chosen if not chosen[s].blocked][:6]:
            await self.refresh_warnings(sym)
        return list(chosen.values())

    def _mark_tax_exempt(self) -> None:
        """국내 ETF·ETN 은 매도 증권거래세가 없다 → 비용 계산에서 빼도록 등록 (미국은 SEC 수수료라 그대로)."""
        if self.s.market != "KR":
            return
        for sym, i in self.info.items():
            if i and i.security_type in ("ETF", "ETN"):
                self.s.risk.tax_exempt.add(sym)

    def _recent_spike(self, symbol: str, now: datetime) -> float:
        ser = self.candles.series.get(symbol)
        if not ser or not ser.recent:
            return 0.0
        cutoff = now - timedelta(minutes=3)
        w = [p for ts, p in ser.recent if ts >= cutoff]
        if len(w) < 2:
            return 0.0
        lo = min(w)
        return (max(w) / lo - 1.0) if lo else 0.0

    def _score(self, w: WatchItem) -> float:
        # 거래대금 순위(유동성) + 등락률 스윗스팟 + RVOL + VWAP 위 여부
        s = max(0.0, (101 - w.rank) / 100) * 2.0
        mid = (self.sc.change_min + self.sc.change_max) / 2
        width = (self.sc.change_max - self.sc.change_min) / 2 or 1
        s += max(0.0, 1 - abs(w.change - mid) / width) * 1.5
        if w.rvol:
            s += min(w.rvol, 8.0) / 8.0 * 2.5
        if w.vwap and w.price:
            s += 0.5 if w.price >= w.vwap else -0.5
        return s

    # ------------------------------------------------------------------ 준비(시드/RVOL)
    def _schedule_prep(self, symbol: str) -> None:
        if symbol in self._prep_tasks and not self._prep_tasks[symbol].done():
            return
        self._prep_tasks[symbol] = asyncio.create_task(self.prepare(symbol))

    async def prepare(self, symbol: str) -> None:
        async with self._prep_sem:
            now = self.clock.now()
            ser = self.candles.series.get(symbol)
            dropped = self._dropped_at.pop(symbol, None)
            if ser is not None and ser.seeded and dropped and now - dropped < timedelta(minutes=2):
                ser.mark_gap(now)               # 빠져 있던 동안의 체결은 못 받았다 → 이번 봉이 끝날 때 토스 분봉으로 채운다
                return                      # 잠깐 빠졌다 돌아온 종목: 기존 봉 그대로 사용
            if ser is not None:
                self.candles.drop(symbol)   # 공백이 생겼으면 오늘 봉을 다시 시드
            try:
                # 오늘 분봉 (최대 390개 → 2페이지)
                bars = await self.md.get_candles_1m(symbol, 200)
                oh, om = (int(x) for x in self.s.profile.open_hm.split(":"))
                if bars and bars[0]["t"].date() == now.date() and \
                        bars[0]["t"].hour * 60 + bars[0]["t"].minute > oh * 60 + om:
                    more = await self.md.get_candles_1m(symbol, 200, before=bars[0]["t"] - timedelta(minutes=1))
                    bars = more + bars
                self.candles.seed_today(symbol, bars, now)
                await self._load_history(symbol, now)
            except BrokerError as e:
                log.warning("prepare %s 실패: %s", symbol, e)
                self.candles.get(symbol).seeded = True  # 실시간 틱만으로 진행

    async def _load_history(self, symbol: str, now: datetime) -> None:
        cached = self._hist.get(symbol)
        if cached and cached[0] == now.date():
            ser = self.candles.get(symbol)
            ser.hist_cum, ser.daily_atr = cached[1], cached[2]
            ser.prev_close, ser.prev_change = (cached[3], cached[4]) if len(cached) > 4 else (None, None)
            return
        days = self.sc.rvol_lookback_days
        try:
            daily = await self.md.get_daily_candles(symbol, max(days + 2, 16))
        except BrokerError:
            daily = []
        past = [d for d in daily if d["t"].date() < now.date() and d.get("c")]
        ser0 = self.candles.get(symbol)
        ser0.daily_atr = daily_atr(past)
        ser0.prev_close = float(past[-1]["c"]) if past else None                       # 12-10 시초 갭·전일 급등 필터
        ser0.prev_change = (float(past[-1]["c"]) / float(past[-2]["c"]) - 1) if len(past) >= 2 and past[-2]["c"] else None
        past_days = [d["t"].date() for d in daily if d["t"].date() < now.date()][-days:]
        result = []
        for d in past_days:
            oh, om = (int(x) for x in self.s.profile.open_hm.split(":"))
            start = datetime.combine(d, datetime.min.time(), tzinfo=now.tzinfo).replace(hour=oh, minute=om)
            end = start + timedelta(minutes=391)
            cached = self.db.cached_candles(symbol, "1m", start.isoformat(), end.isoformat()) if self.db else []
            if len(cached) >= 350:
                result.append([{"t": datetime.fromisoformat(c["ts"]), "v": c["v"]} for c in cached])
                continue
            bars: list[dict] = []
            before = end
            for _ in range(3):
                chunk = await self.md.get_candles_1m(symbol, 200, before=before)
                chunk = [c for c in chunk if c["t"].date() == d]
                if not chunk:
                    break
                bars = chunk + bars
                if chunk[0]["t"] <= start:
                    break
                before = chunk[0]["t"] - timedelta(minutes=1)
            if bars and self.db:
                self.db.cache_candles(symbol, "1m", [(b["t"].isoformat(), b["o"], b["h"], b["l"], b["c"], b["v"]) for b in bars])
            if bars:
                result.append(bars)
        if not result and hasattr(self.md, "syms"):
            # demo: 합성 과거 분봉
            prev = now.replace(hour=16, minute=0) - timedelta(days=1)
            result = [await self.md.get_candles_1m(symbol, 390, before=prev)]
        if result:
            self.candles.set_history_profile(symbol, result)
        ser = self.candles.get(symbol)
        self._hist[symbol] = (now.date(), ser.hist_cum, ser.daily_atr, ser.prev_close, ser.prev_change)
