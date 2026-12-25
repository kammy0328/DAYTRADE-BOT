"""12-25: 리플레이용 시세 묶음을 만들 때 캐시 읽기·유니버스 계산이 화면·매매 루프를 붙잡지 않는다.

12-24 하루에 'PC 가 약 1~5분 멈췄다가 깨어남' 경고 13번, 텔레그램 수신 TimeoutError 35번, WebSocket 재연결 엔진마다 28번.
절전이 아니라(KeepAwake 로 막혀 있음) 장외 전략 계산이 시작될 때마다 수백 종목 × 수십 일 분봉을 루프에서 그대로 읽어서였다.
"""
import asyncio
import random
import time
from datetime import datetime, timedelta

import config.settings as cs
from backtest import toss_dataset as TD
from config.settings import load_settings
from core.clock import KST
from storage.logger_db import LoggerDB


def _cli(days, syms):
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
            d = (before - timedelta(seconds=1)).date()
            st = datetime.combine(d, datetime.min.time(), tzinfo=KST).replace(hour=9)
            rows = [{"t": st + timedelta(minutes=i), "o": 1.0, "h": 1.0, "l": 1.0, "c": 1.0, "v": 1.0} for i in range(390)]
            return [b for b in rows if b["t"] <= before][-n:]
    return Cli()


async def test_cached_load_keeps_loop_responsive(tmp_path, monkeypatch):
    monkeypatch.setattr(cs, "DATA_DIR", tmp_path)
    TD._DAILY.clear()
    today = datetime.now(KST).date()
    days = [today - timedelta(days=i) for i in range(8, 0, -1)]
    syms = [f"{i:06d}" for i in range(1, 9)]
    s = load_settings("paper", market="KR")
    s.db_path = str(tmp_path / "daytrade.sqlite3")
    await TD.build_from_toss(s, "KR", 4, top_n=8, progress=lambda *_: None, cli=_cli(days, syms))   # 캐시 채우기
    from backtest.barstore import BarStore
    real = BarStore.count

    def slow(self, *a, **k):                      # 큰 캐시(2GB)·바쁜 디스크 흉내: 읽을 때마다 조금씩 걸림
        time.sleep(0.004)                         # (12-26: 분봉을 통째로 읽지 않고 날짜별 줄 수만 센다. 그 세는 일이 느린 경우)
        return real(self, *a, **k)
    monkeypatch.setattr(BarStore, "count", slow)
    stamps: list[float] = []
    stop = asyncio.Event()

    async def ticker():
        while not stop.is_set():
            stamps.append(time.perf_counter())
            await asyncio.sleep(0.005)
    t = asyncio.create_task(ticker())
    t0 = time.perf_counter()
    TD._DAILY.clear()
    ds = await TD.build_from_toss(s, "KR", 4, top_n=8, progress=lambda *_: None, cli=_cli(days, syms))
    took = time.perf_counter() - t0
    stop.set()
    await t
    gaps = [b - a for a, b in zip(stamps, stamps[1:])]
    assert len(stamps) >= 10, "시세 묶음을 만드는 동안 루프가 한 번도 돌지 못했다"
    assert took > 0.15                                   # 읽기가 실제로 오래 걸렸는데도
    assert max(gaps) < took * 0.5 and max(gaps) < 0.25   # 루프는 그동안 계속 돌았다 (예전엔 한 덩어리로 멈춤)
    assert ds.bars == {} and ds.store is not None          # 12-26: 분봉은 올려 두지 않고, 필요한 날만 캐시에서 읽는다
    assert all(sum(ds.store.count(k, d) for d in ds.days()) == 4 * 390 for k in syms)
    ds.close()
    TD._DAILY.clear()


def test_plan_days_same_as_per_day_scan():
    """유니버스·전일 종가는 예전 방식(날짜마다 전 종목 일봉을 다시 훑기)과 같은 값."""
    rnd = random.Random(5)
    base = datetime(2026, 12, 1, tzinfo=KST)
    days_all = [(base + timedelta(days=i)).date() for i in range(20)]
    daily = {}
    for i in range(60):
        rows, px = [], rnd.uniform(200, 50000)
        for d in days_all[rnd.randint(0, 4):]:
            px *= 1 + rnd.uniform(-0.1, 0.1)
            rows.append({"t": datetime.combine(d, datetime.min.time(), tzinfo=KST), "c": round(px, 1), "v": float(rnd.randint(0, 9999))})
        daily[f"{i:06d}"] = rows
    for band, min_amount, top_n, inc in ((None, 0.0, 15, False), ((300, 9999), 1e6, 10, True), ((300, 999), 0.0, 5, False)):
        today = days_all[-1]
        days, uni, pc = TD._plan_days(daily, today, inc, 7, top_n, band, min_amount)
        all_days = sorted({c["t"].date() for v in daily.values() for c in v})
        want_days = [d for d in all_days if d < today or (inc and d == today)][-7:]
        ref_u, ref_pc = {}, {}
        for d in want_days:
            vals = []
            for s, rows in daily.items():
                for a, b in zip(rows, rows[1:]):
                    if b["t"].date() == d:
                        ref_pc[(s, d)] = a["c"]
                        if band is not None and not (band[0] <= a["c"] <= band[1]):
                            continue
                        if b["c"] * b["v"] < min_amount:
                            continue
                        vals.append((b["c"] * b["v"], s))
            vals.sort(reverse=True)
            ref_u[d] = [s for _, s in vals[:top_n]]
        assert days == want_days and uni == ref_u and pc == ref_pc and list(uni) == list(ref_u)


async def test_cache_prune_runs_once_a_day_not_every_build(tmp_path, monkeypatch):
    """오래된 캐시 정리는 표 전체를 훑는다 (PC 에서 2GB 넘음). 시세 묶음을 만들 때마다가 아니라 하루 한 번만."""
    monkeypatch.setattr(cs, "DATA_DIR", tmp_path)
    TD._DAILY.clear()
    today = datetime.now(KST).date()
    days = [today - timedelta(days=i) for i in range(8, 0, -1)]
    syms = [f"{i:06d}" for i in range(1, 9)]
    s = load_settings("paper", market="KR")
    s.db_path = str(tmp_path / "daytrade.sqlite3")
    n = []
    real = LoggerDB.prune_candles
    monkeypatch.setattr(LoggerDB, "prune_candles", lambda self, keep=130: (n.append(1), real(self, keep))[1])
    for _ in range(3):
        await TD.build_from_toss(s, "KR", 4, top_n=8, progress=lambda *_: None, cli=_cli(days, syms))
    assert len(n) == 1
