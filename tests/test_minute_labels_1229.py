"""12-29: 토스 1분봉의 시각은 '끝난' 시각이다 (core/bar_label.py). 앱은 '시작 시각'으로 읽어, 시초가·감시 시작 직후 봉·리플레이 RVOL 이
1분씩 어긋났다. 그리고 미국 실시간 체결은 전체 거래량의 15% 라 봉이 끝날 때 토스 분봉으로 맞춘다."""
import asyncio
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

from broker.toss_client import TossClient
from config.settings import Settings
from core.clock import KST
from core.models import Tick
from market_data.candle_builder import CandleBuilder
from storage.logger_db import LoggerDB

D = datetime(2026, 12, 28, tzinfo=KST)


def _at(h, m, s=0):
    return D + timedelta(hours=h, minutes=m, seconds=s)


def _raw(h, m, px, v):
    t = _at(h, m).isoformat()
    return {"timestamp": t, "openPrice": px, "highPrice": px + 10, "lowPrice": px - 10, "closePrice": px, "volume": v}


def _client(pages):
    c = TossClient(Settings(), trading_enabled=False)
    asked = []

    async def req(method, path, group, params=None, **kw):
        asked.append((path, dict(params or {})))
        return {"candles": pages(len(asked))}
    c._request = req
    return c, asked


async def test_minute_candles_are_labelled_by_their_start():
    c, asked = _client(lambda n: [_raw(9, 0, 18_930, 0), _raw(9, 1, 18_980, 24_146)])   # 12-28 042000 과 같은 모양
    rows = await c.get_candles_1m("042000", 200, before=_at(9, 0))
    assert [r["t"] for r in rows] == [_at(8, 59), _at(9, 0)]            # 09:01 라벨 = 09:00~09:01 봉
    assert asked[0][1]["before"] == _at(9, 1).isoformat()               # 물어볼 때도 토스 시각으로
    idx = await c.get_index_candles_1m("KOSPI", 200)
    assert idx[-1]["t"] == _at(9, 0)


async def test_day_open_is_the_first_regular_minute_not_the_filler():
    c, _ = _client(lambda n: [_raw(9, 0, 18_930, 0), _raw(9, 1, 18_980, 24_146), _raw(9, 2, 19_200, 9_000)])
    b = CandleBuilder()
    b.open_at = lambda ts: _at(9, 0)
    now = _at(9, 2, 20)
    b.seed_today("042000", await c.get_candles_1m("042000"), now)
    s = b.get("042000")
    assert s.today_open(now, "09:00") == 18_980                          # 예전: 개장 전 값 18,930
    assert [x.start for x in s.bars1] == [_at(9, 0), _at(9, 1)]          # 방금 끝난 09:01 봉까지 들어 있다 (예전엔 빠짐)
    assert s.cum_vol == 33_146


def test_cache_keeps_toss_time_and_returns_start_time(tmp_path):
    db = LoggerDB(str(tmp_path / "c.sqlite3"), "cache")
    try:
        # 예전 버전이 저장한 줄 (토스 시각 그대로)
        db._exec("INSERT INTO candles_cache(symbol,interval,ts,o,h,l,c,v) VALUES(?,?,?,?,?,?,?,?)",
                 ("A", "1m", _at(9, 1).isoformat(), 1, 1, 1, 1, 5))
        db.cache_candles("A", "1m", [(_at(9, 1).isoformat(), 2, 2, 2, 2, 7)])       # 새 버전: 시작 09:01 봉
        got = db.cached_candles("A", "1m", _at(9, 0).isoformat(), _at(9, 30).isoformat())
        assert [(r["ts"], r["v"]) for r in got] == [(_at(9, 0).isoformat(), 5), (_at(9, 1).isoformat(), 7)]
        raw = [r["ts"] for r in db._query("SELECT ts FROM candles_cache ORDER BY ts")]
        assert raw == [_at(9, 1).isoformat(), _at(9, 2).isoformat()]                 # 같은 봉이 두 줄로 쌓이지 않는다
        db.cache_candles("A", "1d", [(_at(0, 0).isoformat(), 1, 1, 1, 1, 1)])
        assert db.cached_candles("A", "1d", "2026-12-01", "2027-01-01")[0]["ts"] == _at(0, 0).isoformat()   # 일봉은 그대로
    finally:
        db.close()


def test_replay_store_reads_the_same_bars_as_the_app(tmp_path):
    from backtest.barstore import BarStore
    p = str(tmp_path / "c.sqlite3")
    db = LoggerDB(p, "cache")
    db._exec("INSERT INTO candles_cache(symbol,interval,ts,o,h,l,c,v) VALUES('A','1m',?,1,1,1,1,0)", (_at(9, 0).isoformat(),))
    db.cache_candles("A", "1m", [(_at(9, i).isoformat(), 10 + i, 10 + i, 10 + i, 10 + i, 100) for i in range(5)])
    db.close()
    st = BarStore(p, "Asia/Seoul", "09:00", [D.date()])
    try:
        ch = st.chunk("A", D.date())
        assert ch.ts[0] == _at(9, 0) and list(ch.o)[:2] == [10, 11] and len(ch) == 5      # 개장 전 채움 봉은 빠진다
        assert st.ohlc("A", D.date())[0] == 10 and st.count("A", D.date()) == 5
    finally:
        st.close()


# ------------------------------------------------------------------ 전체 거래량으로 맞추기
def _us_series():
    b = CandleBuilder()
    b.open_at = lambda ts: _at(9, 0)
    seed = [{"t": _at(9, i), "o": 100.0, "h": 100.0, "l": 100.0, "c": 100.0, "v": 1000.0} for i in range(10)]
    b.seed_today("X", seed, _at(9, 10, 5))
    return b


def test_fill_bars_replaces_partial_volume_and_vwap():
    b = _us_series()
    s = b.get("X")
    for i in range(10, 13):                                       # 실시간은 15% 만, 가격은 110
        b.on_tick(Tick("X", 110.0, 150.0, _at(9, i, 30)))
    b.on_timer(_at(9, 13, 2))
    assert s.cum_vol == 10_450
    rows = [{"t": _at(9, i), "o": 110.0, "h": 110.0, "l": 110.0, "c": 110.0, "v": 1000.0} for i in range(10, 14)]
    b.on_tick(Tick("X", 111.0, 30.0, _at(9, 13, 3)))                # 다음 봉이 이미 시작됨
    assert b.fill_bars("X", rows, _at(9, 12))
    assert s.cum_vol == 13_030 and [c.volume for c in s.bars1][-3:] == [1000.0] * 3
    assert len(s.bars1) == 13 and s.cur1.volume == 30               # 진행 중인 봉은 건드리지 않는다
    assert abs(s.vwap - (10_000 * 100 + 3000 * 110 + 30 * 111) / 13_030) < 1e-9


def test_fill_bars_changes_nothing_when_the_bar_is_not_there_yet():
    b = _us_series()
    b.on_tick(Tick("X", 110.0, 150.0, _at(9, 10, 30)))
    b.on_timer(_at(9, 11, 2))
    s = b.get("X")
    before = (s.cum_vol, s.vwap, len(s.bars1))
    assert not b.fill_bars("X", [{"t": _at(9, 9), "o": 1, "h": 1, "l": 1, "c": 1, "v": 5}], _at(9, 10))
    assert (s.cum_vol, s.vwap, len(s.bars1)) == before and not s.filled


async def test_full_bars_asks_once_for_all_engines_and_retries_a_late_bar():
    c, asked = _client(lambda n: [_raw(9, 10, 100, 5)] + ([_raw(9, 11, 100, 7)] if n > 1 else []))
    got = await asyncio.gather(*(c.full_bars("042000", _at(9, 10)) for _ in range(3)))
    assert len(asked) == 2 and all(g[-1]["t"] == _at(9, 10) and g[-1]["v"] == 7 for g in got)


@pytest.mark.parametrize("market,partial", [("US", True), ("KR", False)])
async def test_engine_waits_for_full_volume_before_judging(market, partial, monkeypatch):
    import engine as E
    b = _us_series()
    s = b.get("X")
    seen = []
    e = SimpleNamespace(candles=b, market=market, day=D.date(), scanner=SimpleNamespace(watch={"X": 1}), pf=SimpleNamespace(positions={}),
                        FULL_BAR_WAIT_S=1.0, _bar_closed=lambda sym, bar: seen.append(bar.volume))
    asked = []

    async def full(sym, start, n):
        asked.append(start)
        return [{"t": start, "o": 110.0, "h": 110.0, "l": 110.0, "c": 110.0, "v": 5000.0}]
    e.md = SimpleNamespace(full_bars=full, tick_volume_partial=lambda m: partial)
    e._partial_ticks = lambda: E.Engine._partial_ticks(e)
    e._close_full = lambda *a: E.Engine._close_full(e, *a)
    b.on_close.append(lambda sym, bar: E.Engine._on_bar_close(e, sym, bar))
    for i in (10, 11):
        b.on_tick(Tick("X", 110.0, 150.0, _at(9, i, 30)))
        b.on_timer(_at(9, i + 1, 2))
        await asyncio.sleep(0.01)
    assert s.part_start == _at(9, 10)
    if partial:                                                    # 미국: 매 봉
        assert seen == [5000.0, 5000.0] and asked == [_at(9, 10), _at(9, 11)]
    else:                                                          # 국내: 감시를 시작한 1분만
        assert seen == [5000.0, 150.0] and asked == [_at(9, 10)]


def test_gap_is_refilled_from_the_last_full_bar():
    b = _us_series()                                               # 09:09 봉까지 전체 거래량
    s = b.get("X")
    b.on_tick(Tick("X", 110.0, 990.0, _at(9, 10, 30)))
    b.on_timer(_at(9, 11, 2))
    s.mark_gap(_at(9, 13, 20))                                      # 09:11~09:13 에 체결을 못 받음 (09:11 · 09:12 봉은 아예 없음)
    b.on_tick(Tick("X", 110.0, 100.0, _at(9, 13, 40)))
    b.on_timer(_at(9, 14, 2))
    assert s.part_start == s.bars1[-1].start == _at(9, 13) and len(s.bars1) == 12
    rows = [{"t": _at(9, i), "o": 110.0, "h": 110.0, "l": 110.0, "c": 110.0, "v": 1000.0} for i in range(8, 14)]
    assert b.fill_bars("X", rows, _at(9, 13))
    assert [x.start.minute for x in s.bars1] == list(range(14)) and s.cum_vol == 14_000


async def test_engine_judges_with_live_bar_when_full_volume_does_not_come():
    import engine as E
    b = _us_series()
    seen = []
    e = SimpleNamespace(candles=b, market="US", day=D.date(), scanner=SimpleNamespace(watch={"X": 1}), pf=SimpleNamespace(positions={}),
                        FULL_BAR_WAIT_S=0.05, _bar_closed=lambda sym, bar: seen.append(bar.volume))

    async def slow(sym, start, n):
        await asyncio.sleep(5)
    e.md = SimpleNamespace(full_bars=slow, tick_volume_partial=lambda m: True)
    await E.Engine._close_full(e, "X", b.get("X").bars1[-1], b.get("X"))
    assert seen == [1000.0] and e.full_stats["miss"] == 1
