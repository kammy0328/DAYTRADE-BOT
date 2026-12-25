"""12-26: 전 종목 일봉을 파일에 두고, 장이 닫혀 있는 동안은 다시 받지 않는다.

PC 기록: 다시 켠 지 10분 뒤 '_fetch_daily.fd' 작업 7,258개가 줄 서 있었다. 메모리에 둔 일봉은 2시간 뒤 버리고 다시 켜면 사라져,
그때마다 전 종목을 처음부터 다시 받았다 (한 번에 수천 번 호출). 장이 닫힌 뒤 받은 일봉은 다음 장이 열릴 때까지 바뀌지 않는다.
"""
import asyncio
import gzip
import time
from datetime import datetime, timedelta

import pytest

from backtest import toss_dataset as TD
from broker.base_client import BrokerError
from config.settings import load_settings
from core.clock import KST
from core.market import get_tz

ET = get_tz("America/New_York")


def _kst(y, m, d, hh, mm=0):
    return datetime(y, m, d, hh, mm, tzinfo=KST)


def test_closed_since_kr():
    f = lambda now: TD._closed_since("KR", KST, "09:00", now)          # noqa: E731
    assert f(_kst(2026, 12, 28, 10)) is None                           # 월요일 장중
    assert f(_kst(2026, 12, 28, 15, 45)) is None                       # 마감 직후 30분은 아직
    assert f(_kst(2026, 12, 28, 16, 0)) == _kst(2026, 12, 28, 16)      # 마감 30분 뒤부터
    assert f(_kst(2026, 12, 28, 23, 50)) == _kst(2026, 12, 28, 16)
    assert f(_kst(2026, 12, 29, 8, 59)) == _kst(2026, 12, 28, 16)      # 다음 날 개장 전
    assert f(_kst(2026, 12, 26, 12)) == _kst(2026, 12, 25, 16)         # 토요일 → 금요일 마감
    assert f(_kst(2026, 12, 27, 23)) == _kst(2026, 12, 25, 16)         # 일요일
    assert f(_kst(2026, 12, 28, 8)) == _kst(2026, 12, 25, 16)          # 월요일 개장 전


def test_closed_since_us_uses_market_time():
    f = lambda now: TD._closed_since("US", ET, "09:30", now)           # noqa: E731
    assert f(datetime(2026, 12, 28, 12, 0, tzinfo=ET)) is None
    assert f(datetime(2026, 12, 28, 16, 29, tzinfo=ET)) is None
    assert f(datetime(2026, 12, 28, 16, 30, tzinfo=ET)) == datetime(2026, 12, 28, 16, 30, tzinfo=ET)
    # 한국 시각 토요일 새벽 1시 = 미국 금요일 오전 11시 → 미국은 장중
    assert f(_kst(2026, 12, 19, 1)) is None


def test_disk_roundtrip_and_validity(tmp_path):
    p = tmp_path / "cache" / "daily_KR.json.gz"
    t0 = _kst(2026, 12, 24, 0)
    daily = {"005930": [{"t": t0, "o": 1.5, "h": 2.0, "l": 1.0, "c": 1.75, "v": 1e6},
                        {"t": t0 + timedelta(days=1), "o": 2.0, "h": 2.5, "l": 2.0, "c": 2.25, "v": 3e6}], "000660": []}
    at = 1_800_000_000.0
    TD._save_daily_disk(p, at, 80, {"005930": "삼성전자", "000660": "SK하이닉스"}, daily)
    assert not list(p.parent.glob("*.tmp"))
    got = TD._load_daily_disk(p, 80, None, at + 60)                    # 받은 지 2시간 안
    assert got is not None and got[0] == at and got[1] == 80 and got[2]["005930"] == "삼성전자"
    assert got[3]["000660"] == [] and [r["c"] for r in got[3]["005930"]] == [1.75, 2.25]
    assert [r["t"].date() for r in got[3]["005930"]] == [t0.date(), (t0 + timedelta(days=1)).date()]
    assert got[3]["005930"][0]["t"] == t0
    assert TD._load_daily_disk(p, 81, None, at + 60) is None           # 일봉 수가 모자람
    assert TD._load_daily_disk(p, 80, None, at + 3 * 3600) is None     # 장중인데 2시간이 지남
    assert TD._load_daily_disk(p, 80, at - 10, at + 30 * 3600) is not None   # 닫힌 구간 안에서 받은 것 → 오래돼도 씀
    assert TD._load_daily_disk(p, 80, at + 10, at + 30 * 3600) is None       # 그 뒤로 장이 한 번 열렸다 닫힘
    p.write_bytes(b"not a gzip file")
    assert TD._load_daily_disk(p, 80, None, at + 60) is None           # 깨진 파일 → 새로 받는다
    with gzip.open(p, "wt", encoding="utf-8") as f:
        f.write('{"v": 2}')
    assert TD._load_daily_disk(p, 80, None, at + 60) is None


async def test_pool_limits_live_tasks():
    seen, peak = [], [0]

    async def work(x):
        peak[0] = max(peak[0], len(asyncio.all_tasks()))
        await asyncio.sleep(0)
        seen.append(x)
    base = len(asyncio.all_tasks())
    await TD._pool(range(500), work, 8)
    assert sorted(seen) == list(range(500)) and peak[0] <= base + 8    # 예전: 종목마다 하나 (500개)
    await TD._pool([], work, 8)

    async def boom(x):
        raise BrokerError(429, "x")
    with pytest.raises(BrokerError):
        await TD._pool([1, 2, 3], boom, 2)


def _cli(days, syms, log, fail=()):
    class Cli:
        async def _request(self, method, path, group, params=None):
            if path.endswith("/stocks/all"):
                return [{"symbol": s, "name": s} for s in syms] if params["market"] == "KOSPI" else []
            return {"candles": []}

        async def get_daily_candles(self, s, n):
            log.append(s)
            if s in fail:
                raise BrokerError(429, "한도 초과")
            px = 1000.0 + (int(s) % 7) * 500 if s.isdigit() else 5000.0
            return [{"t": datetime.combine(d, datetime.min.time(), tzinfo=KST), "o": px, "h": px, "l": px, "c": px,
                     "v": 1e6 + (int(s) % 13 if s.isdigit() else 0)} for d in days]

        async def get_candles_1m(self, s, n, before=None):
            d = (before - timedelta(seconds=1)).date()
            st = datetime.combine(d, datetime.min.time(), tzinfo=KST).replace(hour=9)
            rows = [{"t": st + timedelta(minutes=i), "o": 1.0, "h": 1.0, "l": 1.0, "c": 1.0, "v": 1.0} for i in range(390)]
            return [b for b in rows if b["t"] <= before][-n:]
    return Cli()


async def test_build_reuses_file_while_market_closed(tmp_path, monkeypatch):
    TD._DAILY.clear()
    today = datetime.now(KST).date()
    days = [today - timedelta(days=i) for i in range(8, 0, -1)]
    syms = [f"{i:06d}" for i in range(1, 9)]
    s = load_settings("paper", market="KR")
    s.db_path = str(tmp_path / "daytrade.sqlite3")
    clock = {"now": _kst(2026, 12, 26, 12)}                             # 토요일 낮
    monkeypatch.setattr(TD, "_now", lambda tz: clock["now"].astimezone(tz))
    monkeypatch.setattr(time, "time", lambda: clock["now"].timestamp())
    log: list = []

    async def build():
        log.clear()
        ds = await TD.build_from_toss(s, "KR", 4, top_n=8, progress=lambda *_: None, cli=_cli(days, syms, log))
        return ds, [x for x in log if x in syms]

    ds1, got = await build()
    assert sorted(got) == syms                                           # 처음: 전 종목을 받는다
    assert (tmp_path / "cache" / "daily_KR.json.gz").exists()
    TD._DAILY.clear()                                                    # 프로그램을 다시 켠 셈
    ds2, got = await build()
    assert got == []                                                     # 다시 받지 않는다
    assert ds2.universe == ds1.universe and ds2.prev_close == ds1.prev_close and sorted(ds2.bars) == sorted(ds1.bars)
    clock["now"] = _kst(2026, 12, 26, 15)                                # 3시간 뒤: 메모리의 것은 내려놓지만 파일을 다시 읽는다
    _, got = await build()
    assert got == [] and all(time.time() - v[4] < 60 for v in TD._DAILY.values())
    clock["now"] = _kst(2026, 12, 28, 8)                                 # 월요일 개장 전: 주말 사이 바뀐 것이 없다
    TD._DAILY.clear()
    _, got = await build()
    assert got == []
    clock["now"] = _kst(2026, 12, 28, 10)                                # 장이 열림 → 오래된 것은 쓰지 않는다
    TD._DAILY.clear()
    _, got = await build()
    assert sorted(got) == syms
    clock["now"] = _kst(2026, 12, 28, 11)                                # 장중에는 예전처럼 2시간 동안만 다시 씀
    TD._DAILY.clear()
    _, got = await build()
    assert got == []
    clock["now"] = _kst(2026, 12, 28, 16, 10)                            # 장이 끝남 → 오늘 봉이 들어간 것으로 새로
    TD._DAILY.clear()
    _, got = await build()
    assert sorted(got) == syms
    TD._DAILY.clear()


async def test_partial_fetch_is_not_kept_on_disk(tmp_path, monkeypatch):
    """받지 못한 종목이 많으면(허용 IP 차단·한도 초과) 파일에 남기지 않는다: 다음 장까지 모자란 것을 계속 쓰게 되므로."""
    TD._DAILY.clear()
    today = datetime.now(KST).date()
    days = [today - timedelta(days=i) for i in range(8, 0, -1)]
    syms = [f"{i:06d}" for i in range(1, 41)]
    s = load_settings("paper", market="KR")
    s.db_path = str(tmp_path / "daytrade.sqlite3")
    clock = {"now": _kst(2026, 12, 26, 12)}
    monkeypatch.setattr(TD, "_now", lambda tz: clock["now"].astimezone(tz))
    monkeypatch.setattr(time, "time", lambda: clock["now"].timestamp())
    log: list = []
    await TD.build_from_toss(s, "KR", 4, top_n=8, progress=lambda *_: None, cli=_cli(days, syms, log, fail=set(syms[:20])))
    assert not (tmp_path / "cache" / "daily_KR.json.gz").exists()
    TD._DAILY.clear()
    log.clear()
    await TD.build_from_toss(s, "KR", 4, top_n=8, progress=lambda *_: None, cli=_cli(days, syms, log))
    assert sorted(x for x in log if x in syms) == syms                   # 다시 받는다
    assert (tmp_path / "cache" / "daily_KR.json.gz").exists()
    TD._DAILY.clear()


async def test_demo_and_memory_db_do_not_touch_disk(tmp_path, monkeypatch):
    assert TD._disk_path(":memory:", "KR") is None and TD._disk_path("", "KR") is None
    assert TD._disk_path(str(tmp_path / "daytrade_us.sqlite3"), "US") == tmp_path / "cache" / "daily_US.json.gz"
