"""12-26: 분봉을 가볍게 들고(열 단위) 캐시 DB 에서 그날 계산에 필요한 날만 읽는다 (backtest/barstore.py).

PC 에서 조합 탐색용 시세 묶음이 6.2GB 였다 (봉마다 dict, 전 종목·전 기간을 한꺼번에). 읽는 값이 같으면 결과도 같아야 하므로,
예전 방식(종목별 전 기간 dict 목록 + 예전 색인)을 여기 그대로 두고 새 방식과 하나하나 대조한다.
(예전 코드 전체와의 대조: 가짜 시장 2개 × 설정 3개 × 10거래일 = 60일, 거래 110건에서 다른 날 0. research/daily/2026-12-25.md)
"""
import bisect
import pickle
import random
from datetime import date, datetime, timedelta

import pytest

from backtest import toss_dataset as TD
from backtest.barstore import FULL_DAY, BarStore, Series
from backtest.market_replay import ReplayDataset, ReplayMarket, replay_day
from backtest.walkforward import make_settings
from config.settings import load_settings
from core.clock import KST, SimClock
from core.market import KR as KR_PROFILE
from storage.logger_db import LoggerDB

TZ = KR_PROFILE.tz


class _OldSeries:
    """12-25 까지의 backtest/market_replay._Series 그대로 (대조용)."""

    def __init__(self, bars):
        self.bars = bars
        self.ts = [b["t"] for b in bars]
        self.cum_amt, self.cum_vol = [], []
        acc, vol, cur_day = 0.0, 0.0, None
        for b in bars:
            if b["t"].date() != cur_day:
                acc, vol, cur_day = 0.0, 0.0, b["t"].date()
            acc += b["c"] * b["v"]
            vol += b["v"]
            self.cum_amt.append(acc)
            self.cum_vol.append(vol)
        self.by_time = {b["t"]: b for b in bars}
        self.day_close, self.day_ohlc = {}, {}
        for b in bars:
            d = b["t"].date()
            self.day_close[d] = b["c"]
            x = self.day_ohlc.get(d)
            if x is None:
                self.day_ohlc[d] = [b["o"], b["h"], b["l"], b["c"]]
            else:
                x[1] = max(x[1], b["h"]); x[2] = min(x[2], b["l"]); x[3] = b["c"]

    def last_idx_before(self, t):
        return bisect.bisect_left(self.ts, t) - 1

    # 예전 ReplayMarket 이 이 색인으로 만들던 답들
    def candles(self, lim, count):
        i = self.last_idx_before(lim)
        return [dict(b) for b in self.bars[max(0, i - count + 1):i + 1]]

    def daily(self, day, count):
        days = sorted(d for d in self.day_close if d <= day)[-count:]
        return [(d, *(self.day_ohlc[d] if d < day else (0, 0, 0, 0))) for d in days]

    def rank(self, cut, day):
        i = self.last_idx_before(cut)
        if i < 0 or self.ts[i].date() != day:
            return None
        return (self.bars[i]["c"], self.cum_amt[i], self.cum_vol[i])


def _days(n, end=date(2026, 12, 18)):
    out, d = [], end
    while len(out) < n:
        if d.weekday() < 5:
            out.append(d)
        d -= timedelta(days=1)
    return out[::-1]


def _market(path, n_sym=10, n_days=10, seed=1, bars_per_day=390, thin=()):
    """가짜 캐시 DB. 빠진 날·드문드문한 날·빠진 분·구간 밖 줄을 섞는다. thin: 하루 30봉쯤만 있는 종목 번호."""
    rnd = random.Random(seed)
    days = _days(n_days)
    syms = [f"{100000 + i * 370:06d}" for i in range(n_sym)]
    db = LoggerDB(path, "cache")
    px = {s: rnd.choice([1500.0, 4200.0, 9800.0, 31000.0]) * rnd.uniform(0.8, 1.2) for s in syms}
    close, amt = {}, {}
    for d in days:
        for k, s in enumerate(syms):
            r = rnd.random()
            if r < 0.05 and k not in thin:
                continue
            keep = None
            if k in thin:
                keep = set(rnd.sample(range(bars_per_day), 30))
            elif r < 0.12:
                keep = set(rnd.sample(range(bars_per_day), rnd.randint(40, 250)))
            elif r < 0.35:
                keep = set(range(bars_per_day)) - set(rnd.sample(range(bars_per_day), rnd.randint(1, 25)))
            t0 = datetime.combine(d, datetime.min.time(), tzinfo=KST).replace(hour=9)
            p = px[s] * (1 + rnd.uniform(-0.03, 0.05))
            jumps = sorted(rnd.sample(range(5, min(330, bars_per_day - 10)), rnd.choice([0, 1, 1, 2, 3])))
            rows, tot = [], 0.0
            for i in range(bars_per_day):
                o = p
                hot = any(j <= i < j + 6 for j in jumps)
                p = p * (1 + (rnd.uniform(0.002, 0.007) if hot else rnd.uniform(-0.0045, 0.0045)))
                v = float(rnd.randint(300_000, 900_000) if hot else rnd.randint(2_000, 60_000))
                hi, lo = max(o, p) * (1 + rnd.uniform(0, 0.003)), min(o, p) * (1 - rnd.uniform(0, 0.003))
                tot += p * v
                if keep is None or i in keep:
                    rows.append(((t0 + timedelta(minutes=i)).isoformat(), round(o, 2), round(hi, 2), round(lo, 2), round(p, 2), v))
            if rnd.random() < 0.2:                       # 구간 밖 줄: 어느 방식도 쓰지 않는다
                rows.append(((t0 - timedelta(minutes=20)).isoformat(), 1.0, 1.0, 1.0, 1.0, 1.0))
                rows.append(((t0 + timedelta(minutes=400)).isoformat(), 2.0, 2.0, 2.0, 2.0, 2.0))
            db.cache_candles(s, "1m", rows)
            close[(s, d)], amt[(s, d)], px[s] = round(p, 2), tot, p
    db.close()
    universe, prev_close = {}, {}
    for i, d in enumerate(days[1:], 1):
        ranked = sorted((s for s in syms if (s, d) in amt), key=lambda s: -amt[(s, d)])
        universe[d] = ranked[:max(4, n_sym - 3)]
        for s in syms:
            pd = next((days[k] for k in range(i - 1, -1, -1) if (s, days[k]) in close), None)
            if pd is not None:
                prev_close[(s, d)] = close[(s, pd)]
    return syms, days, universe, prev_close


def _old_bars(path, syms, days):
    """예전 _cached_bars 가 만들던 것: 종목별로 전 기간의 '구간 안' 줄을 dict 목록으로."""
    db = LoggerDB(path, "cache")
    out = {}
    for s in syms:
        rows = []
        for d in days:
            a, b = (x.isoformat() for x in TD._day_span(d, TZ, 9, 0))
            rows += [TD._bar(c) for c in db.cached_candles(s, "1m", a, b)]
        out[s] = sorted(rows, key=lambda x: x["t"])
    db.close()
    return out


def test_series_from_dicts_matches_old_index():
    rnd = random.Random(7)
    t0 = datetime(2026, 12, 1, 9, 0, tzinfo=KST)
    bars = []
    for d in range(6):
        for i in sorted(rnd.sample(range(390), rnd.randint(5, 390))):
            p = rnd.uniform(900, 1100)
            bars.append({"t": t0 + timedelta(days=d, minutes=i), "o": p, "h": p + rnd.random(), "l": p - rnd.random(),
                         "c": p + rnd.uniform(-1, 1), "v": float(rnd.randint(0, 9999))})
    old, new = _OldSeries(bars), Series(bars)
    assert new.ts == old.ts and list(new.cum_amt) == old.cum_amt and list(new.cum_vol) == old.cum_vol
    assert new.day_close == old.day_close and new.day_ohlc == old.day_ohlc and len(new) == len(bars)
    for _ in range(400):
        t = t0 + timedelta(days=rnd.randint(-1, 6), minutes=rnd.randint(-5, 400), seconds=rnd.choice([0, 0, 1]))
        i = old.last_idx_before(t)
        assert new.last_idx_before(t) == i
        cnt = rnd.choice([1, 3, 200, 400])
        assert new.rows(i - cnt + 1, i + 1) == old.candles(t, cnt)
        b = old.by_time.get(t)
        j = new.index_at(t)
        assert (j < 0) == (b is None) and (b is None or new.bar(j) == b)
        day = t.date()
        got = [(d, *(x if d < day else (0, 0, 0, 0))) for d, *x in new.daily(day, cnt)]
        assert got == old.daily(day, cnt)
    assert Series([]).rows(-5, 0) == [] and Series([]).last_idx_before(t0) == -1 and bool(Series([])) is True


@pytest.fixture(scope="module")
def mkt(tmp_path_factory):
    path = str(tmp_path_factory.mktemp("bars") / "daytrade_cache.sqlite3")
    syms, days, uni, pc = _market(path, n_sym=10, n_days=12, seed=3, thin=(9,))
    return path, syms, days, uni, pc, _old_bars(path, syms, days)


def test_store_answers_match_old_full_dataset(mkt):
    """시세 재생기가 내놓는 답(순위 재료·분봉·일봉·틱)이 예전 전체 묶음과 같다. 드문 종목(하루 30봉)도."""
    path, syms, days, uni, pc, bars = mkt
    old = {s: _OldSeries(b) for s, b in bars.items()}
    store = BarStore(path, "Asia/Seoul", "09:00", days)
    ds = ReplayDataset({}, pc, {s: s for s in syms}, uni, store=store)
    rnd = random.Random(1)
    n = 0
    for day in days[1:]:
        clock = SimClock(datetime.combine(day, datetime.min.time(), tzinfo=TZ).replace(hour=9), manual=True)
        md = ReplayMarket(ds, clock)
        md.day = day
        for minute in [0, 1, 4, 5, 37, 199, 200, 201, 388, 391] + [rnd.randint(0, 391) for _ in range(4)]:
            now = datetime.combine(day, datetime.min.time(), tzinfo=TZ).replace(hour=9) + timedelta(minutes=minute, seconds=rnd.choice([0, 15, 43]))
            clock.set(now)
            cut = now.replace(second=0, microsecond=0)
            for s in syms:
                o, ser = old[s], md.series.get(s)
                r = o.rank(cut, day)
                if ser is None:
                    assert r is None and o.candles(cut, 200) == [] and o.daily(day, 16) == []
                    continue
                i = ser.last_idx_before(cut)
                got = (ser.c[i], ser.cum_amt[i], ser.cum_vol[i]) if i >= 0 and ser.ts[i].date() == day else None
                assert got == r, (s, day, minute)
                for cnt in (1, 200, 400):
                    assert ser.rows(i - cnt + 1, i + 1) == o.candles(cut, cnt), (s, day, minute, cnt)
                # 스캐너가 앞의 5거래일 분봉을 받는 방식 그대로 (market_data/scanner._load_history):
                # 그날 끝에서부터 200개씩 최대 세 번, 그 날짜의 봉만 골라 쓴다
                past = [d for d, *_ in o.daily(day, 16) if d < day][-5:]
                for pd in past:
                    start = datetime.combine(pd, datetime.min.time(), tzinfo=TZ).replace(hour=9)

                    def history(ask):
                        got, before = [], start + timedelta(minutes=391)
                        for _ in range(3):
                            chunk = [c for c in ask(min(cut, before + timedelta(seconds=1))) if c["t"].date() == pd]
                            if not chunk:
                                break
                            got = chunk + got
                            if chunk[0]["t"] <= start:
                                break
                            before = chunk[0]["t"] - timedelta(minutes=1)
                        return got
                    new_h = history(lambda lim: ser.rows(ser.last_idx_before(lim) - 199, ser.last_idx_before(lim) + 1))
                    assert new_h == history(lambda lim: o.candles(lim, 200)), (s, day, pd)
                for cnt in (2, 3, 16, 200):
                    new_daily = [(d, *((o_, h, l, c) if d < day else (0, 0, 0, 0))) for d, o_, h, l, c in ser.daily(day, cnt)]
                    assert new_daily == o.daily(day, cnt), (s, day, cnt)
                b = o.by_time.get(cut)
                k = ser.index_at(cut)
                assert (k < 0) == (b is None) and (b is None or ser.bar(k) == b)
                n += 1
    assert n > 1000
    store.close()


async def test_replay_day_same_trades_with_store_as_with_full_dicts(tmp_path):
    """엔진까지 돌린 하루 결과(거래·신호)가 같다. (이 가짜 시장은 12-16·12-17 에 매수·익절·트레일링 청산이 난다)"""
    path = str(tmp_path / "daytrade_cache.sqlite3")
    syms, days, uni, pc = _market(path, n_sym=10, n_days=12, seed=8, thin=(9,))
    bars = _old_bars(path, syms, days)
    names = {s: f"종목{s[-3:]}" for s in syms}
    full = ReplayDataset(bars=bars, prev_close=pc, names=names, universe=uni)
    lazy = ReplayDataset({}, pc, names, uni, store=BarStore(path, "Asia/Seoul", "09:00", days))

    def norm(r):
        return ([{k: v for k, v in t.items() if k != "id"} for t in r["trades"]], r["signals"],
                [b["detail"] for b in r["blocked_detail"]], r["open_positions"], r["slip"])
    n_tr = 0
    for i, day in enumerate(days[-3:-1]):
        out = []
        for tag, ds in (("full", full), ("lazy", lazy)):
            s = make_settings("KR", {"scanner.min_trading_amount": 0, "scanner.min_rvol": 0})
            until = datetime.combine(day, datetime.min.time(), tzinfo=TZ).replace(hour=12, minute=0)
            out.append(norm(await replay_day(s, ds, day, str(tmp_path / f"{tag}{i}.sqlite3"), until=until)))
        assert out[0] == out[1], day
        n_tr += len(out[0][0])
    assert n_tr >= 2, "가짜 시장에서 거래가 나지 않았다 (대조가 의미 없음)"
    assert lazy.store._n_bars < sum(len(b) for b in bars.values())     # 전 기간을 올리지 않았다
    lazy.close()


def test_window_reaches_back_far_enough_for_thin_symbols(mkt):
    """하루 30봉뿐인 종목: '최근 200봉'이 여러 날에 걸친다 → 앞의 봉이 400개가 될 때까지 더 앞 날도 읽는다."""
    path, syms, days, uni, pc, bars = mkt
    thin = syms[9]
    store = BarStore(path, "Asia/Seoul", "09:00", days)
    ser = store.series(thin, days[-1])
    old = _OldSeries(bars[thin])
    lim = datetime.combine(days[-1], datetime.min.time(), tzinfo=TZ).replace(hour=9, minute=3)
    i = ser.last_idx_before(lim)
    assert ser.rows(i - 199, i + 1) == old.candles(lim, 200) and len(old.candles(lim, 200)) == 200
    assert len({t.date() for t in ser.ts}) > 6                        # 5일보다 더 앞까지
    full_day = syms[0]
    ser2 = store.series(full_day, days[-1])
    assert len({t.date() for t in ser2.ts}) <= 7                      # 봉이 많은 종목은 그날 + 앞의 5거래일쯤
    store.close()


def test_lru_drops_old_chunks_and_counts_missing(mkt):
    path, syms, days, uni, pc, bars = mkt
    store = BarStore(path, "Asia/Seoul", "09:00", days, cap_bars=1500)
    for d in days:
        store.chunk(syms[0], d)
    assert store._n_bars <= 1500 + 390 and len(store._chunks) < len(days)
    n0 = store.loads
    store.chunk(syms[0], days[-1])
    assert store.loads == n0                                           # 방금 쓴 것은 다시 읽지 않는다
    store.chunk(syms[0], days[0])
    assert store.loads == n0 + 1                                       # 내려놓은 것은 다시 읽는다
    for s in syms:
        want = [d for d in days if sum(1 for b in bars[s] if b["t"].date() == d) < FULL_DAY]
        assert store.missing(s) == want
        assert store.dates(s) == sorted({b["t"].date() for b in bars[s]})
        assert store.rows(s) == bars[s]
    store.close()


def test_dataset_with_store_survives_pickle(mkt):
    """다른 프로세스로 넘길 때: 올려 둔 분봉·연결은 넘기지 않고 자리(경로·날짜)만 넘긴다."""
    path, syms, days, uni, pc, bars = mkt
    ds = ReplayDataset({}, pc, {s: s for s in syms}, uni, store=BarStore(path, "Asia/Seoul", "09:00", days))
    ds.store.series(syms[0], days[-1])
    ds.index_series()
    blob = pickle.dumps(ds)
    assert len(blob) < 200_000
    back = pickle.loads(blob)
    assert back.universe == uni and back.store.days == days and back.store._n_bars == 0
    a, b = ds.store.series(syms[1], days[-1]), back.store.series(syms[1], days[-1])
    assert a.ts == b.ts and list(a.c) == list(b.c)
    ds.close(); back.close()


async def test_builder_returns_store_backed_dataset_and_fetches_only_missing(tmp_path):
    """build_from_toss: 분봉을 통째로 올리지 않는다. 캐시에 다 있는 날은 받지 않고, 모자란 날만 받아 캐시에 쌓는다."""
    TD._DAILY.clear()
    today = datetime.now(KST).date()
    days = [today - timedelta(days=i) for i in range(8, 0, -1)]
    syms = [f"{i:06d}" for i in range(1, 9)]
    asked: list = []

    class Cli:
        async def _request(self, method, path, group, params=None):
            if path.endswith("/stocks/all"):
                return [{"symbol": s, "name": s} for s in syms] if params["market"] == "KOSPI" else []
            return {"candles": []}

        async def get_daily_candles(self, s, n):
            px = 1000.0 + (int(s) % 7) * 500 if s.isdigit() else 5000.0
            return [{"t": datetime.combine(d, datetime.min.time(), tzinfo=KST), "o": px, "h": px, "l": px, "c": px,
                     "v": 1e6 + (int(s) % 13 if s.isdigit() else 0)} for d in days]

        async def get_candles_1m(self, s, n, before=None):
            asked.append((s, (before - timedelta(seconds=1)).date()))
            d = (before - timedelta(seconds=1)).date()
            st = datetime.combine(d, datetime.min.time(), tzinfo=KST).replace(hour=9)
            rows = [{"t": st + timedelta(minutes=i), "o": 1.0, "h": 1.0, "l": 1.0, "c": 1.0, "v": 1.0} for i in range(390)]
            return [b for b in rows if b["t"] <= before][-n:]
    s = load_settings("paper", market="KR")
    s.db_path = str(tmp_path / "daytrade.sqlite3")
    ds = await TD.build_from_toss(s, "KR", 4, top_n=8, progress=lambda *_: None, cli=Cli())
    assert ds.bars == {} and ds.store is not None and ds.n_symbols() == len(ds.names)
    assert {x[0] for x in asked} >= set(syms) and all(ds.store.count(k, d) == 390 for k in syms for d in ds.days())
    ser = ds.store.series(syms[0], ds.days()[-1])
    assert len(ser) == 390 * len(ds.days()) or len(ser) >= 390 * 2
    ds.close()
    asked.clear()
    TD._DAILY.clear()
    ds2 = await TD.build_from_toss(s, "KR", 4, top_n=8, progress=lambda *_: None, cli=Cli())
    assert [x for x in asked if x[0] in syms] == []                    # 다 있는 날은 다시 받지 않는다
    assert ds2.universe == ds.universe and ds2.prev_close == ds.prev_close and ds2.index_bars.keys() == ds.index_bars.keys()
    ds2.close()
    TD._DAILY.clear()
