"""12-29 점검: 미국 동전주 '실제 0회 · 리플레이 6~7회'가 이틀(12-24, 12-28) 이어졌다. 실제 신호는 모두 'RVOL 부족'으로 막혔다.

- 일지의 감시 종목 순위 거래량(토스 순위의 하루 누적 거래량, 계속 늘어나기만 함)과 같은 구간의 실시간 1분봉 거래량을 맞춰 보니
  미국은 실시간 체결로 잡힌 양이 전체의 6~37% 뿐이었다 (XRX 12-28: 순위 5,600만 주 증가 · 실시간 509만 주).
- 실제 RVOL = (분봉으로 채운 오늘 앞부분 + 일부만 오는 실시간 체결) ÷ 과거 같은 시각 누적(분봉, 전체 거래량)이라 장이 갈수록 낮아졌다
  (XRX +33% 인 날 RVOL 13 → 0.67). 리플레이는 정규장 분봉 거래량을 그대로 틱으로 넣으므로 같은 종목이 기준을 넘는다.
- 고친 방법: 미국(실시간 체결이 일부만 오는 시장)에서는 스캔마다 순위의 하루 누적 거래량 증가분으로 정규장 누적 거래량을 맞춘다.
  장 시작 뒤 첫 스캔 때 정규장 봉 거래량과 순위 거래량을 기준점으로 잡고, 그 뒤 순위 거래량이 늘어난 만큼 더한다.
  프리마켓 거래량은 넣지 않는다 (리플레이도 정규장 봉만 쓴다). 국내·리플레이는 예전과 같다.
"""
import asyncio
from datetime import datetime, timedelta
from types import SimpleNamespace
from zoneinfo import ZoneInfo

from broker.base_client import RankingItem, StockInfo
from core.models import Tick
from market_data.candle_builder import CandleBuilder
from market_data.scanner import Scanner

ET = ZoneInfo("America/New_York")
D = datetime(2026, 12, 28, tzinfo=ET)
OPEN = D.replace(hour=9, minute=30)


def _hist_days(n=3, per_min=1000.0):
    days = []
    for k in range(1, n + 1):
        day0 = OPEN - timedelta(days=k)
        days.append([{"t": day0 + timedelta(minutes=i), "v": per_min} for i in range(390)])
    return days


def _seed_bars(until_min: int, per_min=1000.0, pre_min=60, pre_per_min=5000.0):
    """오늘 08:30~ 프리마켓 + 09:30~ 정규장 분봉 (REST 분봉은 전체 거래량)."""
    bars = []
    for i in range(pre_min):
        t = OPEN - timedelta(minutes=pre_min - i)
        bars.append({"t": t, "o": 1.0, "h": 1.0, "l": 1.0, "c": 1.0, "v": pre_per_min})
    for i in range(until_min):
        bars.append({"t": OPEN + timedelta(minutes=i), "o": 1.0, "h": 1.0, "l": 1.0, "c": 1.0, "v": per_min})
    return bars


def _feed_partial(cb, sym, start_min, end_min, per_min=1000.0, share=0.1):
    """실시간 체결: 분마다 전체의 share 만 온다."""
    for i in range(start_min, end_min):
        t = OPEN + timedelta(minutes=i, seconds=5)
        cb.on_tick(Tick(sym, 1.0, per_min * share, t))


def test_series_day_volume_corrects_partial_ticks():
    cb = CandleBuilder(grace_s=0)
    cb.set_history_profile("XRX", _hist_days())
    now = OPEN + timedelta(minutes=90)
    cb.seed_today("XRX", _seed_bars(90), now)
    s = cb.series["XRX"]
    pre_vol = 60 * 5000.0
    day_vol = pre_vol + 90 * 1000.0                     # 순위의 하루 누적 (프리마켓 포함)
    s.note_day_volume(now, day_vol, OPEN)
    assert abs(s.rvol(now) - 1.0) < 0.02                # 프리마켓은 빼고 정규장만 (리플레이와 같은 기준)
    _feed_partial(cb, "XRX", 90, 180)                   # 90분 동안 실시간은 10% 만
    now2 = OPEN + timedelta(minutes=180)
    s.note_day_volume(now2, day_vol + 90 * 1000.0, OPEN)
    assert abs(s.rvol(now2) - 1.0) < 0.02


def test_series_without_day_volume_keeps_old_behaviour():
    cb = CandleBuilder(grace_s=0)
    cb.set_history_profile("A", _hist_days())
    now = OPEN + timedelta(minutes=90)
    cb.seed_today("A", _seed_bars(90, pre_min=0), now)
    _feed_partial(cb, "A", 90, 180, share=1.0)
    s = cb.series["A"]
    assert abs(s.rvol(OPEN + timedelta(minutes=180)) - 1.0) < 0.02


def test_day_volume_before_open_is_ignored():
    cb = CandleBuilder(grace_s=0)
    cb.set_history_profile("A", _hist_days())
    pre = OPEN - timedelta(minutes=10)
    cb.seed_today("A", _seed_bars(0), pre)
    s = cb.series["A"]
    s.note_day_volume(pre, 300000.0, OPEN)
    assert s.vol_anchor is None and s.ext_vol is None


class _MD:
    def __init__(self, partial):
        self.partial = partial
        self.day_vol = 0.0

    def tick_volume_partial(self, market):
        return self.partial and market == "US"

    async def get_rankings(self, kind, count, ex, market="KR"):
        return [RankingItem(1, "XRX", 1.0, 0.8, 0.25, self.day_vol, self.day_vol * 1.0)]

    async def get_stocks(self, syms):
        return {s: StockInfo(s, s, "NASDAQ", "STOCK", True) for s in syms}


class _Clock:
    def __init__(self, t):
        self.t = t

    def now(self):
        return self.t


def _scanner(md, now):
    sc = SimpleNamespace(ranking_kinds=["MARKET_TRADING_AMOUNT"], min_price=0.5, max_price=0, min_trading_amount=0,
                         allow_etf=False, allow_preferred=False, exclude_symbols=[], change_min=0.05, change_max=0.6,
                         overheat_block=0.9, min_rvol=3.0, spike_block_pct=1.0, min_amt5m=0, watch_slots=3)
    s = SimpleNamespace(scanner=sc, market="US", profile=SimpleNamespace(open_hm="09:30"))
    cb = CandleBuilder(grace_s=0)
    scn = Scanner(s, md, cb, _Clock(now))
    scn._recent_spike = lambda sym, now: 0.0
    scn._score = lambda w: 1.0
    return scn, cb


def _run_scan(scn, now):
    scn.clock.t = now

    async def go():
        async def _noop(*a, **k):
            return set()
        scn._schedule_prep = lambda sym: None          # 이미 시드한 봉을 그대로 쓴다
        scn.refresh_warnings = _noop
        return await scn.scan()
    return asyncio.run(go())


def test_scanner_uses_ranking_volume_only_when_ticks_are_partial():
    for partial, expect_fixed in ((True, True), (False, False)):
        md = _MD(partial)
        now = OPEN + timedelta(minutes=90)
        scn, cb = _scanner(md, now)
        cb.set_history_profile("XRX", _hist_days(per_min=300.0))     # 평소의 1/3 → 오늘 RVOL 약 3.3
        cb.seed_today("XRX", _seed_bars(90, pre_min=0), now)
        md.day_vol = 30 * 5000.0 + 90 * 1000.0              # 순위 거래량에는 (시드에 없던) 프리마켓도 들어 있다
        _run_scan(scn, now)
        _feed_partial(cb, "XRX", 90, 180)
        md.day_vol += 90 * 1000.0
        now2 = OPEN + timedelta(minutes=180)
        _run_scan(scn, now2)
        rv = cb.series["XRX"].rvol(now2)
        if expect_fixed:
            assert rv > 3.0, rv                              # 리플레이처럼 기준(3배)을 넘는다
        else:
            assert cb.series["XRX"].ext_vol is None          # 국내·리플레이: 예전 계산 그대로
