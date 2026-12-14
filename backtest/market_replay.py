"""시장 전체 리플레이 (페이퍼 트레이딩 재현).

실제 엔진(Engine)을 그대로 띄우고, 시세 클라이언트만 '과거 1분봉 재생기'로 바꿔 끼운다.
스캐너(랭킹·필터·구독 교체) → 봉 집계 → 전략 → 리스크 → 주문 상태머신 → 가상 체결 → 장 마감 청산까지
라이브 paper 모드와 같은 코드 경로를 탄다.

입력 데이터 (ReplayDataset)
  bars[symbol]      : [{"t": datetime(KST, 분 시작), "o","h","l","c","v"}...] 여러 날 포함, 시간순
  prev_close[(symbol, date)] : 전일 종가
  names[symbol], universe[date] : 그날 스캐너가 볼 수 있는 종목 (거래대금 상위 N)
  index_bars["KOSPI"/"KOSDAQ"], index_prev_close[(idx, date)]

틱 재생: 각 1분봉을 시가→(양봉: 저가→고가 / 음봉: 고가→저가)→종가 4틱으로 분 안에서 순서대로 재생.
랭킹/분봉 조회는 '현재 시각 이전에 완성된 봉'만 사용해 미래 데이터를 보지 않는다.

한계 (결과 해석 시 주의)
- 유니버스를 '그날 장 마감 기준 거래대금 상위'로 잡으므로 종목 풀 자체에 약간의 사후 선택 편향이 있다
- 과거 VI·투자경고 이력이 없어 해당 차단 로직은 재현되지 않는다
- 1분봉 내부 경로를 4틱으로 근사하므로 실제 호가 대기열·체결 순서와 다를 수 있다
"""
from __future__ import annotations

import asyncio
import bisect
import tempfile
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path

from broker.base_client import ConnState, MarketDataClient, RankingItem, StockInfo
from broker.paper_broker import PaperBroker
from config.settings import Settings
from core.clock import SimClock
from core.models import ExitReason, Tick
from engine import Engine
from storage.logger_db import build_report


@dataclass
class ReplayDataset:
    bars: dict[str, list[dict]]
    prev_close: dict[tuple, float]
    names: dict[str, str]
    universe: dict[date, list[str]]
    index_bars: dict[str, list[dict]] = field(default_factory=dict)
    index_prev_close: dict[tuple, float] = field(default_factory=dict)
    investor: dict = field(default_factory=dict)   # {종목: {날짜 iso: {"inst": 기관 순매수 주, "frgn": ...}}} (국내, 있으면)

    def days(self) -> list[date]:
        return sorted(self.universe)

    def series_cache(self) -> tuple[dict, dict]:
        """종목별 시세 묶음(누적 거래대금·시각 색인)을 한 번만 만든다. 12-09: 리플레이 하루마다 전체 기간·전 종목을 다시
        만들었다 (40일 150종목이면 하루 계산마다 1~2초 낭비). 읽기만 하므로 같은 묶음의 모든 계산이 같이 쓴다."""
        c = self.__dict__.get("_series")
        if c is None:
            c = ({s: _Series(b) for s, b in self.bars.items()}, {s: _Series(b) for s, b in self.index_bars.items()})
            self.__dict__["_series"] = c
        return c


class _Series:
    """심볼 하나의 시간순 봉 + 누적 거래대금 (당일 기준) 인덱스."""

    def __init__(self, bars: list[dict]):
        self.bars = bars
        self.ts = [b["t"] for b in bars]
        self.cum_amt: list[float] = []
        self.cum_vol: list[float] = []
        acc, vol, cur_day = 0.0, 0.0, None
        for b in bars:
            if b["t"].date() != cur_day:
                acc, vol, cur_day = 0.0, 0.0, b["t"].date()
            acc += b["c"] * b["v"]
            vol += b["v"]
            self.cum_amt.append(acc)
            self.cum_vol.append(vol)
        self.by_time = {b["t"]: b for b in bars}
        self.day_close: dict = {}
        self.day_ohlc: dict = {}
        for b in bars:
            d = b["t"].date()
            self.day_close[d] = b["c"]
            x = self.day_ohlc.get(d)
            if x is None:
                self.day_ohlc[d] = [b["o"], b["h"], b["l"], b["c"]]
            else:
                x[1] = max(x[1], b["h"]); x[2] = min(x[2], b["l"]); x[3] = b["c"]

    def last_idx_before(self, t: datetime) -> int:
        return bisect.bisect_left(self.ts, t) - 1


class ReplayMarket(MarketDataClient):
    def __init__(self, ds: ReplayDataset, clock):
        self.ds = ds
        self.clock = clock
        self.tz = clock.tz
        self.conn = ConnState(connected=True)
        self.on_tick = None
        self.on_orderbook = None
        self.on_reconnected = None
        self.subs: list[str] = []
        self.series, iser = ds.series_cache()
        self.top = 0                                   # 0 = 그날 유니버스 전부 (replay_day 가 설정값으로 정함)
        self.iseries = iser
        self.day: date | None = None

    def _cut(self) -> datetime:
        return self.clock.now().replace(second=0, microsecond=0)   # 이 시각 이전에 시작한 봉 = 완성봉

    async def start(self) -> None: ...
    async def close(self) -> None: ...

    async def set_tick_subscriptions(self, symbols, market="KR"):
        self.subs = list(dict.fromkeys(symbols))
        self.conn.subscribed = [f"trade:kr:{s}" for s in self.subs]

    async def get_rankings(self, kind="MARKET_TRADING_AMOUNT", count=100, exclude_caution=True, market="KR"):
        cut = self._cut()
        out = []
        uni = self.ds.universe.get(self.day, [])
        for sym in (uni[:self.top] if self.top else uni):
            ser = self.series.get(sym)
            if not ser:
                continue
            i = ser.last_idx_before(cut)
            if i < 0 or ser.ts[i].date() != self.day:
                continue
            pc = self.ds.prev_close.get((sym, self.day))
            if not pc:
                continue
            last = ser.bars[i]["c"]
            out.append([sym, last, pc, ser.cum_amt[i], ser.cum_vol[i]])
        if kind == "TOP_GAINERS":
            out.sort(key=lambda x: x[1] / x[2], reverse=True)
        elif kind == "MARKET_TRADING_VOLUME":
            out.sort(key=lambda x: x[4], reverse=True)
        else:
            out.sort(key=lambda x: x[3], reverse=True)
        return [RankingItem(i + 1, s, last, pc, last / pc - 1, vol, amt)
                for i, (s, last, pc, amt, vol) in enumerate(out[:count])]

    async def get_stocks(self, symbols):
        return {s: StockInfo(s, self.ds.names.get(s, s), "", "STOCK", s.endswith("0") if s[:1].isdigit() else True)
                for s in symbols}

    async def get_warnings(self, symbol):
        return []

    async def get_price_limits(self, symbol):
        pc = self.ds.prev_close.get((symbol, self.day))
        return (pc * 1.3, pc * 0.7) if pc else (None, None)

    async def get_candles_1m(self, symbol, count=200, before=None):
        ser = self.series.get(symbol)
        if not ser:
            return []
        lim = self._cut()
        if before is not None:
            lim = min(lim, before + timedelta(seconds=1))
        i = ser.last_idx_before(lim)
        return [dict(b) for b in ser.bars[max(0, i - count + 1):i + 1]]

    async def get_daily_candles(self, symbol, count=2):
        ser = self.series.get(symbol)
        if not ser:
            return []
        days = sorted(d for d in ser.day_close if d <= self.day)[-count:]
        out = []
        for d in days:
            o, h, l, c = ser.day_ohlc[d] if d < self.day else (0, 0, 0, 0)
            out.append({"t": datetime.combine(d, datetime.min.time(), tzinfo=self.tz), "o": o, "h": h, "l": l,
                        "c": c, "v": 0})
        return out

    async def get_index_prices(self, symbols):
        out = {}
        cut = self._cut()
        for s in symbols:
            ser = self.iseries.get(s)
            if ser:
                i = ser.last_idx_before(cut)
                if i >= 0 and ser.ts[i].date() == self.day:
                    out[s] = ser.bars[i]["c"]
        return out

    async def get_index_candles_1m(self, symbol, count=200):
        ser = self.iseries.get(symbol)
        if not ser:
            return []
        i = ser.last_idx_before(self._cut())
        return [dict(b) for b in ser.bars[max(0, i - count + 1):i + 1]]

    async def get_index_prev_close(self, symbol):
        return self.ds.index_prev_close.get((symbol, self.day))

    async def get_market_calendar(self, market="KR"):
        d = self.day
        if self.tz.key == "Asia/Seoul":
            s = d.isoformat()
            return {"startTime": f"{s}T09:00:00+09:00", "singlePriceAuctionStartTime": f"{s}T15:20:00+09:00",
                    "endTime": f"{s}T15:30:00+09:00"}
        o = datetime.combine(d, datetime.min.time(), tzinfo=self.tz).replace(hour=9, minute=30)
        return {"startTime": o.isoformat(), "endTime": o.replace(hour=16, minute=0).isoformat()}


async def _drain(n: int = 4) -> None:
    for _ in range(n):
        await asyncio.sleep(0)


# 1분봉 안의 가격 순서. auto: 양봉은 시가→저가→고가→종가 (트레일링 스톱이 고점 뒤 저가에 걸리는 경우를 놓쳐 낙관적일 수 있음).
# worst: 모든 봉을 시가→고가→저가→종가 (고점을 먼저 찍고 내려옴, 보유 중 스톱에 가장 불리) — 결과가 봉 안 순서에 얼마나 기대는지 확인용
PATH_MODE = "auto"


async def replay_day(settings: Settings, ds: ReplayDataset, day: date, db_path: str,
                     until: datetime | None = None, log=None) -> dict:
    tz = settings.profile.tz
    oh, om = (int(x) for x in settings.profile.open_hm.split(":"))
    open_dt = datetime.combine(day, datetime.min.time(), tzinfo=tz).replace(hour=oh, minute=om)
    start = open_dt - timedelta(minutes=2)
    clock = SimClock(start, manual=True)
    md = ReplayMarket(ds, clock)
    md.day = day
    md.top = int(getattr(settings.scanner, "replay_top", 0) or 0)
    paper = PaperBroker(settings, clock, cash=settings.risk.capital, participation=0.3)
    settings.db_path = db_path
    eng = Engine(settings, clock, md=md, trading=paper)
    eng.trading.on_order_update = eng.om.on_broker_update
    eng.schedule.apply_calendar(await md.get_market_calendar())
    eng._apply_events()                        # 경제 일정 규칙도 실전과 같게 (끈 후보와 비교해 검증)
    end = until or open_dt + timedelta(minutes=391)
    m = start
    while m <= end:
        clock.set(m)
        await eng._tick_schedule()
        if eng.phase.value in ("PREOPEN", "OPENING", "TRADING", "NO_NEW_ENTRY") and not eng.risk.kill.active:
            await eng.scanner.scan()
            await _drain()
        elif eng.pf.positions:
            eng.scanner.held = set(eng.pf.positions)
            await md.set_tick_subscriptions(eng.scanner.subscriptions())
        if eng.phase.value not in ("CLOSED", "AFTER"):
            await eng._regime_step()
            await _drain()
        for k in range(4):
            ts = m + timedelta(seconds=1 + 14 * k)
            clock.set(ts)
            for sym in list(md.subs):
                b = md.series[sym].by_time.get(m) if sym in md.series else None
                if b is None:
                    continue
                path = [b["o"], b["h"], b["l"], b["c"]] if PATH_MODE == "worst" or b["c"] < b["o"] else \
                    [b["o"], b["l"], b["h"], b["c"]]
                eng._on_tick(Tick(sym, path[k], b["v"] / 4, ts))
                await _drain()
            await eng.om.manage()
            await _drain()
            await eng._tick_schedule()
            await _drain()
        m += timedelta(minutes=1)
    # 데이터가 장 마감 전에 끊긴 경우 등 남은 포지션은 마지막 가격(슬리피지 1틱)으로 강제 청산해 손익에 포함
    await eng.om.cancel_all()
    await _drain()
    for sym, p in list(eng.pf.positions.items()):
        px = eng.last_price(sym) or p.avg_price
        p.exiting = False
        await eng.om.submit_exit(sym, p.qty, ExitReason.MARKET_CLOSE)
        await _drain()
        eng._on_tick(Tick(sym, px, 1e12, clock.now()))
        await _drain()
    trades = eng.db.trades_for_day(day.isoformat())
    signals = eng.db._query("SELECT kind, COUNT(*) n FROM signals WHERE day=? GROUP BY kind", (day.isoformat(),))
    blocked = eng.db._query("SELECT detail FROM signals WHERE day=? AND kind='ENTRY_SIGNAL'", (day.isoformat(),))
    res = {"day": day.isoformat(), "trades": trades, "signals": {r["kind"]: r["n"] for r in signals},
           "blocked_detail": blocked, "open_positions": {s: p.qty for s, p in eng.pf.positions.items()},
           "unrealized": eng.pf.unrealized_net(), "kill": eng.risk.kill.__dict__,
           "regime_lock_seen": eng.regime.lock_reason, "slip": eng.exec_stats()}
    # 하루 재생이 끝나면 엔진이 띄운 보조 작업(비상손절 동기화, 청산 확인 등)을 정리
    for t in asyncio.all_tasks():
        if t is not asyncio.current_task():
            t.cancel()
    await asyncio.sleep(0)
    eng.db.close()
    return res


def cleanup_temp(max_age_s: float = 6 * 3600) -> int:
    """예전 버전이 남긴 리플레이 임시 폴더(%TEMP%\\replay_*) 정리. 12-09: 리플레이마다 날짜별 DB 를 만들고 지우지 않아
    계산할수록 임시 폴더에 쌓였다. 6시간 지난 것만 (지금 다른 계산이 쓰는 것은 건드리지 않음)."""
    import shutil
    import time as _time
    n = 0
    root = Path(tempfile.gettempdir())
    try:
        olds = [p for p in root.glob("replay_*") if p.is_dir() and _time.time() - p.stat().st_mtime > max_age_s]
    except OSError:
        return 0
    for p in olds:
        shutil.rmtree(p, ignore_errors=True)
        n += 1
    return n


async def run_replay(settings_factory, ds: ReplayDataset, days: list[date], until_last: datetime | None = None,
                     progress=print) -> dict:
    import shutil
    tmp = Path(tempfile.mkdtemp(prefix="replay_"))
    per_day, all_trades = [], []
    try:
        for i, d in enumerate(days):
            s = settings_factory()
            until = until_last if (until_last and d == days[-1]) else None
            r = await replay_day(s, ds, d, str(tmp / f"{d}.sqlite3"), until)
            rep = build_report(r["trades"], s.risk.capital, d.isoformat())
            rep["signals"] = r["signals"]
            rep["open_positions"] = r["open_positions"]
            rep["kill"] = r["kill"]["active"]
            rep["slip"] = r.get("slip")
            per_day.append(rep)
            all_trades.extend(r["trades"])
            progress(f"{d} 거래 {rep['trades']}회 순손익 {rep['net']:+,.0f}원 ({rep['net_pct']*100:+.2f}%)"
                     f" 승률 {rep['win_rate']*100:.0f}% 신호 {r['signals'].get('ENTRY_SIGNAL', 0)}건"
                     + (" · 킬스위치" if r["kill"]["active"] else ""))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)       # 날짜별 DB 는 결과를 읽은 뒤 필요 없음 (예전엔 안 지워 임시 폴더에 쌓임)
    s = settings_factory()
    total = build_report(all_trades, s.risk.capital, f"{days[0]}~{days[-1]}")
    total["per_day"] = per_day
    total["trade_rows"] = all_trades
    return total
