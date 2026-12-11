"""내 주식 지킴이: 사용자 몫만 계산 · 손절선 아래면 하루 한 번 묻기 · 확인해야만 팔기."""
import asyncio
from datetime import date
from types import SimpleNamespace

from broker.base_client import Holding
from execution.my_stocks import MyStocks


class _DB:
    def __init__(self):
        self.kv = {}

    def kv_get(self, k, d=None):
        return self.kv.get(k, d)

    def kv_set(self, k, v):
        self.kv[k] = v


class _Eng:
    def __init__(self):
        self.db = _DB()
        self.market = "KR"
        self.day = date(2026, 12, 11)
        self.pf = SimpleNamespace(positions={}, baseline={"005930": 10, "069500": 5, "000660": 3})
        self.prof = SimpleNamespace(label="국내")
        self.trend_syms = {"069500"}
        self.managed_extra = set()
        self.saver = None
        self.scanner = SimpleNamespace(name=lambda s: s)
        self.open = True
        self.sold = []
        self.logs = []

    def _is_market_hours(self):
        return self.open

    def last_price(self, sym):
        return None

    def log(self, *a):
        self.logs.append(a)

    async def lane_trade(self, sym, side, qty, ref, tag):
        self.sold.append((sym, side, qty))
        self.pf.baseline[sym] -= qty
        return qty, ref, 100.0, ""


def _holds(px=88_000):
    return [Holding("005930", "삼성전자", 10, 100_000, px),
            Holding("069500", "KODEX 200", 5, 30_000, 25_000),
            Holding("000660", "SK하이닉스", 3, 200_000, 210_000)]


def test_rows_exclude_managed_and_compute_return():
    my = MyStocks(_Eng())
    rows = my.refresh(_holds())
    assert [r["symbol"] for r in rows] == ["005930", "000660"]     # 중기 추세 ETF 제외, 수익률 낮은 순
    r = rows[0]
    assert r["qty"] == 10 and abs(r["pct"] + 0.12) < 1e-9 and r["below"]
    assert not rows[1]["below"]


def test_bot_position_share_is_not_mine():
    e = _Eng()
    e.pf.positions["005930"] = SimpleNamespace(qty=4)
    e.pf.baseline["005930"] = 6
    rows = MyStocks(e).refresh(_holds())
    assert rows[0]["symbol"] == "005930" and rows[0]["qty"] == 6


def test_asks_once_and_sells_only_on_accept():
    e = _Eng()
    my = MyStocks(e)
    asked = []

    async def propose(text, acc, dec, dl, key):
        asked.append((text, acc, dec, key))
        return True
    my.propose = propose
    my.refresh(_holds())
    asyncio.run(my.check())
    my.refresh(_holds())
    asyncio.run(my.check())
    assert len(asked) == 1 and not e.sold                             # 하루 한 번, 묻기만
    assert asked[0][3] == "myKR0059302026-12-11"
    out = asyncio.run(asked[0][1]())                                 # 텔레그램에서 손절 확인
    assert "손절" in out and e.sold == [("005930", "SELL", 10)]


def test_hold_skips_today_and_closed_market_refuses():
    e = _Eng()
    my = MyStocks(e)
    my.refresh(_holds())
    my.hold("005930")
    calls = []

    async def propose(*a):
        calls.append(a)
    my.propose = propose
    my.refresh(_holds())
    asyncio.run(my.check())
    assert not calls
    e.open = False
    r = asyncio.run(my.sell("005930"))
    assert not r["ok"] and not e.sold


def test_stop_off_never_asks():
    e = _Eng()
    my = MyStocks(e)
    my.set_stop(0)
    rows = my.refresh(_holds(50_000))
    assert not any(r["below"] for r in rows)
