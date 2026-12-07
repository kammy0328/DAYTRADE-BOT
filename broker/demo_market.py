"""데모용 가상 시세 (API 키 없이 UI·엔진 전체 흐름을 돌려보기 위한 용도).

종목명은 모두 가상이다. 실제 시장과 무관하며 전략 성과 검증용이 아니다.
- 종목별 랜덤워크 + 간헐적 모멘텀 버스트(거래량 동반 급등) + 급락 이벤트
- 10% 이상 급변 시 정적 VI 를 흉내 내어 2분간 틱 정지
- 지수(KOSPI/KOSDAQ)도 랜덤워크, 가끔 하락 국면을 만들어 시장 필터가 동작하는 모습을 보여준다
"""
from __future__ import annotations

import asyncio
import math
import random
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from broker.base_client import ConnState, MarketDataClient, RankingItem, StockInfo, Warning_
from core.clock import KST
from core.market import MARKETS
from core.models import Tick
from core.ticks import add_ticks, round_to_tick

_NAMES = [
    ("D00010", "한빛반도체"), ("D00020", "새솔바이오"), ("D00030", "누리로보틱스"), ("D00040", "가온에너지"),
    ("D00050", "다온전자"), ("D00060", "미르소프트"), ("D00070", "하람제약"), ("D00080", "온새미화학"),
    ("D00090", "별빛게임즈"), ("D00100", "라온모빌리티"), ("D00110", "푸른조선"), ("D00120", "아라디스플레이"),
    ("D00130", "도담항공"), ("D00140", "이음통신"), ("D00150", "여울푸드"), ("D00160", "해솔이차전지"),
    ("D00170", "마루건설"), ("D00180", "윤슬엔터"), ("D00190", "그린나래AI"), ("D00200", "단비헬스"),
    ("D00210", "초롱소재"), ("D00220", "늘봄금융"), ("D00230", "아름드리철강"), ("D00240", "바람우주"),
    ("D00250", "나래방산"), ("D00260", "소담뷰티"), ("D00270", "한결물산"), ("D00280", "슬기클라우드"),
    ("D00290", "꽃담의료기"), ("D00300", "새벽수소"),
    ("D00310", "데모스팩7호"), ("D00320", "한빛반도체우"), ("D00330", "데모 레버리지 ETF"),
]
_US_NAMES = [
    ("DMRB", "Demo Robotics"), ("DMQB", "Demo Quantum Bits"), ("DMSL", "Demo Solar Labs"), ("DMBX", "Demo Biotherapeutics"),
    ("DMCH", "Demo Chips"), ("DMNV", "Demo Nuclear Ventures"), ("DMAI", "Demo AI Systems"), ("DMSP", "Demo Space Lines"),
    ("DMCR", "Demo Crypto Miners"), ("DMEV", "Demo Electric Motors"), ("DMCL", "Demo Cloud Logic"), ("DMGN", "Demo Genomics"),
    ("DMDR", "Demo Drones"), ("DMFS", "Demo Fintech Stack"), ("DMBT", "Demo Battery Tech"), ("DMHL", "Demo Health Labs"),
    ("DMSC", "Demo Semi Capital"), ("DMGM", "Demo Gaming"), ("DMDF", "Demo Defense"), ("DMRT", "Demo Retail Tech"),
    ("DMQC", "Demo Quantum Cloud"), ("DMLX", "Demo Lidar X"), ("DMHY", "Demo Hydrogen"), ("DMCY", "Demo Cyber Shield"),
    ("DMAC", "Demo Acquisition Corp"),
]


@dataclass
class _Sym:
    symbol: str
    name: str
    prev_close: float
    price: float
    sigma: float
    lam: float           # 초당 체결 빈도
    vol_unit: float      # 체결 1건 평균 수량
    security_type: str = "STOCK"
    is_common: bool = True
    burst_left: float = 0.0
    burst_dir: int = 0
    cum_vol: float = 0.0
    cum_amt: float = 0.0
    vi_until: datetime | None = None
    vi_ref: float = 0.0
    target: float = 0.0
    hist_scale: float = 1.0   # 과거 평균 대비 오늘 거래량 배율의 역수 (RVOL 연출)
    bars: dict = field(default_factory=dict)   # minute(datetime) -> [o,h,l,c,v]
    hist_profile: list = field(default_factory=list)


def _poisson(lam: float) -> int:
    if lam <= 0:
        return 0
    L, k, p = math.exp(-lam), 0, 1.0
    while True:
        k += 1
        p *= random.random()
        if p <= L:
            return k - 1


def _u_profile(minute_idx: int) -> float:
    # 장 초반·후반 거래량이 많은 U자형
    x = minute_idx / 390.0
    return 0.55 + 2.2 * math.exp(-x * 9) + 0.9 * math.exp(-(1 - x) * 12)


class DemoMarket(MarketDataClient):
    def __init__(self, clock, seed: int | None = 7, market: str = "KR"):
        self.market = market
        self.prof = MARKETS[market]
        self.sec = "STOCK" if market == "KR" else "US_STOCK"
        oh, om = self.prof.open_hm.split(":")
        self.open_hm = (int(oh), int(om))
        self.clock = clock
        self.rng = random.Random(seed)
        random.seed(seed)
        self.conn = ConnState(connected=True)
        self.on_tick = None
        self.on_orderbook = None
        self.on_reconnected = None
        self.paper = None   # PaperBroker (VI 정지 연동)
        self._subs: list[str] = []
        self._task: asyncio.Task | None = None
        self.syms: dict[str, _Sym] = {}
        if market == "KR":
            self.index = {"KOSPI": [2650.0, 2650.0, 0.00004], "KOSDAQ": [860.0, 860.0, 0.00006]}
        else:
            self.index = {"SPY": [612.0, 612.0, 0.00004], "QQQ": [538.0, 538.0, 0.00006]}
        self.index_bars: dict[str, dict] = {k: {} for k in self.index}
        self._index_drift = 0.0
        self._last_t: datetime | None = None
        self._build_universe()

    def _build_universe(self) -> None:
        r = self.rng
        if self.market == "US":
            for sym, name in _US_NAMES:
                base = round(r.choice([4.6, 11.8, 23.5, 47.0, 96.0, 182.0, 344.0]) * r.uniform(0.85, 1.15), 2)
                gap = r.uniform(-0.03, 0.09)
                s = _Sym(sym, name, prev_close=base, price=round(base * (1 + gap), 2), sigma=r.uniform(0.6, 1.6),
                         lam=r.uniform(1.5, 4.0), vol_unit=r.uniform(60, 400) * (40 / base) ** 0.7,
                         security_type="US_STOCK")
                s.target = s.price
                s.hist_scale = r.uniform(0.2, 0.8)
                self.syms[sym] = s
            return
        for sym, name in _NAMES:
            base = r.choice([3_200, 6_800, 12_400, 18_900, 27_500, 43_000, 68_000, 121_000])
            base = round_to_tick(base * r.uniform(0.8, 1.2))
            gap = r.uniform(-0.03, 0.09)
            st = "ETF" if "ETF" in name else "STOCK"
            s = _Sym(sym, name, prev_close=base, price=round_to_tick(base * (1 + gap), security_type=st),
                     sigma=r.uniform(0.6, 1.6), lam=r.uniform(1.2, 3.5),
                     vol_unit=r.uniform(40, 260) * (40_000 / base) ** 0.7, security_type=st,
                     is_common=not name.endswith("우"))
            s.target = s.price
            s.hist_scale = r.uniform(0.2, 0.8)
            self.syms[sym] = s

    # ------------------------------------------------------------------ lifecycle
    async def start(self) -> None:
        now = self.clock.now()
        self._warmup(now)
        self._last_t = now
        if self._task is None:
            self._task = asyncio.create_task(self._run(), name="demo-market")

    async def close(self) -> None:
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass

    def _open_dt(self, now: datetime) -> datetime:
        return now.replace(hour=self.open_hm[0], minute=self.open_hm[1], second=0, microsecond=0)

    def _in_session(self, now: datetime) -> bool:
        o = self._open_dt(now)
        close = o + timedelta(minutes=390)
        return o <= now < close

    def _warmup(self, now: datetime) -> None:
        """09:00 부터 현재까지 분봉을 빠르게 생성 (VWAP/RVOL 이 장중 시작해도 맞도록)."""
        t = self._open_dt(now)
        while t < now:
            self._advance(t, 20.0, emit=False)
            t += timedelta(seconds=20)

    async def _run(self) -> None:
        while True:
            await asyncio.sleep(0.25)
            now = self.clock.now()
            dt = (now - self._last_t).total_seconds() if self._last_t else 0.25
            self._last_t = now
            if self._in_session(now):
                self._advance(now, min(dt, 5.0), emit=True)

    # ------------------------------------------------------------------ simulation
    def _advance(self, now: datetime, dt: float, emit: bool) -> None:
        r = random
        # 지수
        if r.random() < 0.0015 * dt:
            self._index_drift = r.choice([-1, 1, 1]) * r.uniform(0.000001, 0.000004)
        if r.random() < 0.002 * dt:
            self._index_drift = 0.0
        for k, v in self.index.items():
            v[0] *= 1 + r.gauss(self._index_drift * dt, v[2] * math.sqrt(dt))
            self._bar(self.index_bars[k], now, v[0], 0)
        subs = set(self._subs)
        minute_idx = max(0, int((now - self._open_dt(now)).total_seconds() // 60))
        for s in self.syms.values():
            if s.vi_until and now < s.vi_until:
                continue
            if s.vi_until and now >= s.vi_until:
                s.vi_until = None
                if self.paper:
                    self.paper.halted.discard(s.symbol)
                s.price = add_ticks(s.price, r.choice([-3, 2, 4, 6]), self._sec(s))
            if s.burst_left <= 0 and r.random() < 0.003 * dt:
                s.burst_left = r.uniform(60, 240)
                s.burst_dir = 1 if r.random() < 0.72 else -1
            act = _u_profile(minute_idx) * (4.0 if s.burst_left > 0 else 1.0)
            n = min(12, _poisson(s.lam * act * dt))
            for _ in range(n):
                up_p = 0.5 + self._index_drift * 20000
                if s.burst_left > 0:
                    up_p += 0.2 * s.burst_dir
                up_p += (s.target - s.price) / s.prev_close * 0.8  # 평균회귀 약간
                step = 1 if r.random() < min(0.9, max(0.1, up_p)) else -1
                if r.random() < 0.35:
                    step = 0
                if r.random() < 0.05 * s.sigma:
                    step *= 2
                newp = add_ticks(s.price, step * (3 if self.market == "US" else 1), self._sec(s)) if step else s.price
                upper = round_to_tick(s.prev_close * 1.3, "down", self._sec(s))
                lower = round_to_tick(s.prev_close * 0.7, "up", self._sec(s))
                newp = min(max(newp, lower), upper)
                vol = max(1.0, r.lognormvariate(math.log(s.vol_unit * (2.6 if s.burst_left > 0 else 1.0)), 0.9))
                s.price = newp
                s.cum_vol += vol
                s.cum_amt += vol * newp
                self._bar(s.bars, now, newp, vol)
                if emit and s.symbol in subs and self.on_tick:
                    self.on_tick(Tick(s.symbol, newp, vol, now))
                # 정적 VI 흉내: 기준가 대비 ±10% (국내만)
                ref = s.vi_ref or s.prev_close
                if self.market == "KR" and abs(newp / ref - 1) >= 0.10:
                    s.vi_until = now + timedelta(minutes=2)
                    s.vi_ref = newp
                    if self.paper and emit:
                        self.paper.halted.add(s.symbol)
                    break
            s.burst_left -= dt

    @staticmethod
    def _bar(bars: dict, now: datetime, price: float, vol: float) -> None:
        m = now.replace(second=0, microsecond=0)
        b = bars.get(m)
        if b is None:
            bars[m] = [price, price, price, price, vol]
        else:
            b[1] = max(b[1], price)
            b[2] = min(b[2], price)
            b[3] = price
            b[4] += vol

    def _sec(self, s: _Sym) -> str:
        return s.security_type if self.market == "KR" or s.security_type.startswith("US") else "US_STOCK"

    # ------------------------------------------------------------------ MarketDataClient
    async def set_tick_subscriptions(self, symbols: list[str], market: str = "KR") -> None:
        self._subs = list(dict.fromkeys(symbols))
        self.conn.subscribed = [f"trade:kr:{s}" for s in self._subs]
        self.conn.last_msg_mono = asyncio.get_event_loop().time()

    async def get_candles_1m(self, symbol, count=200, before=None):
        if symbol in self.index:
            return await self.get_index_candles_1m(symbol, count)
        s = self.syms.get(symbol)
        if not s:
            return []
        now = self.clock.now()
        end = before or now
        out = []
        today_open = self._open_dt(now)
        if end <= today_open:
            # 과거 일자 분봉: U자 프로필 기반 합성 (RVOL 기준선)
            day_open = self._open_dt(end)
            mins = int((end - day_open).total_seconds() // 60)
            base_rate = s.lam * s.vol_unit * 60 * s.hist_scale
            for i in range(max(0, mins - count + 1), mins + 1):
                v = base_rate * _u_profile(i) * self.rng.uniform(0.7, 1.3)
                out.append({"t": day_open + timedelta(minutes=i), "o": s.prev_close, "h": s.prev_close,
                            "l": s.prev_close, "c": s.prev_close, "v": v})
            return out
        for m in sorted(s.bars):
            if m <= end:
                o, h, l, c, v = s.bars[m]
                out.append({"t": m, "o": o, "h": h, "l": l, "c": c, "v": v})
        return out[-count:]

    async def get_daily_candles(self, symbol, count=2):
        d = self.clock.now().replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=1)
        if symbol in self.index:
            pc = self.index[symbol][1]
            return [{"t": d, "o": pc, "h": pc, "l": pc, "c": pc, "v": 0}]
        s = self.syms.get(symbol)
        if not s:
            return []
        pc = s.prev_close
        out = []
        for i in range(min(count, 15), 0, -1):
            out.append({"t": d - timedelta(days=i - 1), "o": pc, "h": pc * 1.03, "l": pc * 0.97, "c": pc, "v": 0})
        return out

    async def get_rankings(self, kind="MARKET_TRADING_AMOUNT", count=100, exclude_caution=True, market="KR"):
        items = sorted(self.syms.values(), key=lambda s: s.cum_amt, reverse=True)
        return [RankingItem(i + 1, s.symbol, s.price, s.prev_close, s.price / s.prev_close - 1, s.cum_vol, s.cum_amt)
                for i, s in enumerate(items[:count])]

    async def get_stocks(self, symbols):
        out = {}
        for sym in symbols:
            s = self.syms.get(sym)
            if s:
                out[sym] = StockInfo(sym, s.name, "KOSDAQ" if self.market == "KR" else "NASDAQ",
                                     "STOCK" if self.market == "US" else s.security_type, s.is_common)
        return out

    async def get_warnings(self, symbol):
        s = self.syms.get(symbol)
        if s and s.vi_until and self.clock.now() < s.vi_until:
            return [Warning_("VI_STATIC", self.clock.now().date().isoformat(), None)]
        return []

    async def get_price_limits(self, symbol):
        s = self.syms[symbol]
        if self.market == "US":
            return None, None
        return round_to_tick(s.prev_close * 1.3, "down"), round_to_tick(s.prev_close * 0.7, "up")

    async def get_index_prices(self, symbols):
        return {k: self.index[k][0] for k in symbols if k in self.index}

    async def get_index_candles_1m(self, symbol, count=200):
        bars = self.index_bars.get(symbol, {})
        out = [{"t": m, "o": b[0], "h": b[1], "l": b[2], "c": b[3], "v": 0} for m, b in sorted(bars.items())]
        return out[-count:]

    async def get_index_prev_close(self, symbol):
        return self.index[symbol][1] if symbol in self.index else None

    async def get_market_calendar(self, market="KR"):
        o = self._open_dt(self.clock.now())
        cal = {"startTime": o.isoformat(), "endTime": (o + timedelta(minutes=390)).isoformat()}
        if self.market == "KR":
            cal["singlePriceAuctionStartTime"] = (o + timedelta(minutes=380)).isoformat()
        return cal

    def last_price(self, symbol: str) -> float | None:
        s = self.syms.get(symbol)
        return s.price if s else None


def demo_start_time(now: datetime | None = None, market: str = "KR") -> datetime:
    """가장 최근 평일, 개장 1분 30초 뒤 (시장 현지 시각)."""
    prof = MARKETS[market]
    now = (now or datetime.now(KST)).astimezone(prof.tz)
    d = now
    while d.weekday() >= 5:
        d -= timedelta(days=1)
    h, m = (int(x) for x in prof.open_hm.split(":"))
    return d.replace(hour=h, minute=m, second=0, microsecond=0) + timedelta(seconds=90)
