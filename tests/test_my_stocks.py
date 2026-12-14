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

    async def propose(text, acc, dec, dl, key, al="수락", *ex):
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


def _up_holds():
    return [Holding("000660", "SK하이닉스", 4, 200_000, 250_000)]       # 평균 대비 +25%


def test_take_profit_asks_and_half_sell():
    e = _Eng()
    e.pf.baseline["000660"] = 4
    my = MyStocks(e)
    asked = []

    async def propose(text, acc, dec, dl, key, al="수락", *ex):
        asked.append((text, acc, dec, dl, key, al))
    my.propose = propose
    rows = my.refresh(_up_holds())
    assert rows[0]["up"] == "tp" and rows[0]["net_if_sold"] > 0
    asyncio.run(my.check())
    asyncio.run(my.check())
    assert len(asked) == 1 and asked[0][4] == "muKR0006602026-12-11" and asked[0][5] == "전부 매도"
    assert "익절" in asked[0][0] and not e.sold
    r = asyncio.run(my.sell("000660", 0.5))
    assert r["ok"] and e.sold == [("000660", "SELL", 2)]


def test_spike_is_30min_surge_and_only_in_profit():
    e = _Eng()
    e.pf.baseline["000660"] = 4
    from datetime import datetime

    class _Md:
        def __init__(self, low):
            self.low = low

        async def get_daily_candles(self, sym, n):
            return [{"t": datetime(2026, 12, 10), "c": 200_000.0}]

        async def get_candles_1m(self, sym, n):
            return [{"l": self.low, "c": self.low}] * n
    e.md = _Md(225_000.0)
    my = MyStocks(e)
    my.set_pct("tp_pct", 0.5)                     # 익절선은 멀리 → 급등만
    asked = []

    async def propose(text, *a):
        asked.append(text)
    my.propose = propose
    h = [Holding("000660", "SK하이닉스", 4, 230_000, 240_000)]       # 평균 대비 +4.3%, 30분 저점 225,000 → +6.7%
    my.refresh(h)
    asyncio.run(my.check())
    assert len(asked) == 1 and "30분" in asked[0] and "급등" in asked[0]
    my.hold("000660", "up")
    my.refresh(h)
    assert my.rows[0]["up_held"]
    asyncio.run(my.check())
    assert len(asked) == 1


def test_spike_ignored_while_in_loss():
    e = _Eng()
    e.pf.baseline["000660"] = 4
    from datetime import datetime

    class _Md:
        async def get_daily_candles(self, sym, n):
            return [{"t": datetime(2026, 12, 10), "c": 150_000.0}]          # 오늘 +60% 라도

        async def get_candles_1m(self, sym, n):
            return [{"l": 150_000.0}] * n
    e.md = _Md()
    my = MyStocks(e)
    asked = []

    async def propose(text, *a):
        asked.append(text)
    my.propose = propose
    my.refresh([Holding("000660", "SK하이닉스", 4, 260_000, 240_000)])   # 평균보다 아래 (−7.7%)
    asyncio.run(my.check())
    assert not asked and my.rows[0]["up"] is None


def test_alert_has_half_button_that_sells_half():
    e = _Eng()
    e.pf.baseline["000660"] = 4
    my = MyStocks(e)
    asked = []

    async def propose(text, acc, dec, dl, key, al="수락", *ex):
        asked.append(ex)
    my.propose = propose
    my.refresh(_up_holds())
    asyncio.run(my.check())
    half, label = asked[0]
    assert label == "절반 매도 (2주)"
    assert "2주" in asyncio.run(half()) and e.sold == [("000660", "SELL", 2)]


def test_sell_exact_qty():
    e = _Eng()
    e.pf.baseline["000660"] = 4
    my = MyStocks(e)
    my.refresh(_up_holds())
    assert asyncio.run(my.sell("000660", qty=3))["ok"] and e.sold == [("000660", "SELL", 3)]


def test_hide_removes_from_rows_alerts_and_unhide_restores():
    e = _Eng()
    my = MyStocks(e)
    assert my.st["hidden"] == []                                    # 국내는 기본으로 빼는 종목 없음
    my.refresh(_holds())
    asked = []

    async def propose(*a):
        asked.append(a)
    my.propose = propose
    n0 = len(my.rows)
    has = lambda: any(r["symbol"] == "005930" for r in my.rows)      # noqa: E731
    assert my.hide("005930")["ok"] and not has()
    my.refresh(_holds())
    asyncio.run(my.check())
    assert not has() and not any("삼성전자" in str(a[0]) for a in asked) and "삼성전자" not in my.text()
    assert my.view()["hidden"] == [{"symbol": "005930", "name": "삼성전자"}]
    my.hide("005930", False)
    assert len(my.refresh(_holds())) == n0


def test_us_hides_selina_by_default():
    e = _Eng()
    e.market = "US"
    e.pf.baseline["SLNAF"] = 380
    my = MyStocks(e)
    rows = my.refresh([Holding("SLNAF", "셀리나 호스피탈리티", 380, 0.0405, 0.0001)])
    assert rows == [] and my.st["hidden"] == ["SLNAF"]
