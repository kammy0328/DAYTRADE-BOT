"""차트 봉 단위: 토스 1분봉을 묶기 · 일봉 · 토스에서 직접 한 매매 표시."""
import asyncio
from datetime import datetime, timedelta, date
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import engine as E

KST = ZoneInfo("Asia/Seoul")


class _Md:
    def __init__(self, rows):
        self.rows = rows
        self.calls = 0

    async def get_candles_1m(self, sym, n, before=None):
        self.calls += 1
        rs = [r for r in self.rows if before is None or r["t"] <= before]
        return rs[-n:]

    async def get_daily_candles(self, sym, n):
        return [{"t": datetime(2026, 12, d, tzinfo=KST), "o": 1, "h": 2, "l": 0.5, "c": 1.5, "v": 10} for d in (9, 10, 11)]


def _eng(rows):
    e = SimpleNamespace(md=_Md(rows), tz=KST, last_price=lambda s: None, mode="live", day=date(2026, 12, 11))
    for n in ("chart_tf", "_minutes", "_utc_off", "toss_fills"):
        setattr(e, n, getattr(E.Engine, n).__get__(e))
    e.chart = lambda sym, all_fills=False: {"fills": [], "symbol": sym}
    e.bot_oids = lambda: ({"b1"}, set())
    return e


def test_aggregate_5m_from_minutes():
    t0 = datetime(2026, 12, 11, 9, 0, tzinfo=KST)
    rows = [{"t": t0 + timedelta(minutes=i), "o": 100 + i, "h": 101 + i, "l": 99 + i, "c": 100.5 + i, "v": 10} for i in range(450)]
    e = _eng(rows)
    p = asyncio.run(e.chart_tf("005930", "5m"))
    b = p["bars"]
    assert len(b) == 90 and b[0]["t"] == int(t0.timestamp()) and b[0]["o"] == 100 and b[0]["c"] == 104.5
    assert b[0]["h"] == 105 and b[0]["l"] == 99 and b[0]["v"] == 50 and p["tf"] == "5m"
    assert e.md.calls >= 3                                  # 200개씩 여러 쪽


def test_daily_bars():
    p = asyncio.run(_eng([]).chart_tf("005930", "1d"))
    assert len(p["bars"]) == 3 and p["bars"][-1]["t"] == int(datetime(2026, 12, 11, tzinfo=KST).timestamp())


def test_toss_fills_mine_and_bot_history():
    e = _eng([])
    e.ledger = SimpleNamespace(st={"orders": {
        "u1": {"id": "u1", "sym": "005930", "side": "BUY", "qty": 3, "px": 100, "at": "2026-12-03T10:00:00+09:00"},
        "b1": {"id": "b1", "sym": "005930", "side": "SELL", "qty": 1, "px": 101, "at": "2026-12-10T10:00:00+09:00"},
        "x": {"id": "x", "sym": "000660", "side": "BUY", "qty": 1, "px": 1, "at": "2026-12-10T10:00:00+09:00"}}})
    only_mine = e.toss_fills("005930")
    assert [f["mine"] for f in only_mine] == [True] and only_mine[0]["at"] == "12-03 10:00"
    both = e.toss_fills("005930", all_bot=True)
    assert [f["side"] for f in both] == ["BUY", "SELL"] and both[1]["mine"] is False
