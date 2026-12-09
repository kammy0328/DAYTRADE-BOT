"""밤사이 보유: 150일선 위일 때 종가 단일가에 사서 다음 날 시가에 팔기, 검증, 가상 → 실거래."""
import asyncio
from datetime import date, datetime, timedelta
from types import SimpleNamespace
from zoneinfo import ZoneInfo

from execution import overnight as O


def _days(n, start=date(2010, 1, 4)):
    out, d = [], start
    while len(out) < n:
        if d.weekday() < 5:
            out.append(d)
        d += timedelta(days=1)
    return out


def test_backtest_only_holds_above_average_and_pays_cost():
    days = _days(400)
    rows = [(d, 100 + i + 0.5, 100 + i) for i, d in enumerate(days)]     # 매일 밤 +0.5 갭
    bt = O.backtest(rows, start="2010-01-01")
    assert all(r == 0.0 for r in bt["rule"][:148])                       # 150일이 차기 전엔 쉼
    assert bt["rule"][-1] > 0 and abs(bt["rule"][-1] - (1.5 / 498 - O.COST)) < 1e-6   # 전날 종가 498 → 시가 499.5


def test_consistency_and_validation_gate():
    days = _days(3600)
    y = [(d, 100 * 1.0004 ** i * 1.001, 100 * 1.0004 ** i) for i, d in enumerate(days)]
    good = [(d, o, c) for d, o, c in y[-80:]]
    bad = [(d, o * 1.01, c) for d, o, c in y[-80:]]
    assert O.consistency(y, good)["avg"] < 1e-9
    assert "어긋나" in O.validate(y, bad)["why"]
    assert O.validate(y, good[:10]).get("short")
    v = O.validate(y, good)
    assert "rule" in v and v["cons"]["n"] == 60


class Eng:
    def __init__(self, now, phase, price=80_000.0, mode="live"):
        self.tz = ZoneInfo("Asia/Seoul")
        self._now = now.replace(tzinfo=self.tz)
        self.clock = SimpleNamespace(now=lambda: self._now)
        self.phase = SimpleNamespace(value=phase)
        self.mode = mode
        self.price = price
        self.md = SimpleNamespace()
        self.risk = SimpleNamespace(manual_pause=False, armed=True)
        self.trades, self.logs = [], []
        self.held = 0
        eng = self

        class Tr:
            async def get_buying_power(self, market="KR"):
                return 5_000_000.0

            async def get_holdings(self, market="KR"):
                return [SimpleNamespace(symbol=O.SYM, qty=eng.held)]
        self.trading = Tr()

    def last_price(self, s):
        return self.price

    def log(self, *a):
        self.logs.append(a)

    async def lane_trade(self, sym, side, qty, ref, tag, wait_s=30):
        self.trades.append((side, qty, wait_s))
        self.held += qty if side == "BUY" else -qty
        return qty, self.price, 0.0, ""


def _sleeve(tmp_path, eng, live=True):
    r = SimpleNamespace(engines={"KR": eng}, assets=SimpleNamespace(now_view={"total": 7_000_000}),
                        _shared=SimpleNamespace(trading_enabled=live))
    s = O.OvernightSleeve(r, tmp_path)
    s.closes = [70_000.0] * 160                                          # 평균 7만 < 지금 8만 → 위

    async def no_refresh(main, force=False):
        return None
    s.refresh = no_refresh
    return s


def test_paper_buys_at_closing_auction_and_sells_next_open(tmp_path):
    e = Eng(datetime(2026, 12, 10, 15, 22), "CLOSING_AUCTION")
    s = _sleeve(tmp_path, e)
    asyncio.run(s.tick())
    pb = s.st["paper"]
    assert pb["qty"] > 0 and pb["entry_day"] == "2026-12-10" and s.st["sig"]["above"]
    asyncio.run(s.tick())                                                # 같은 날 다시 안 삼
    assert s.round_trips() == 0 and len([t for t in s.st["trades"] if t[3] == "BUY"]) == 1
    e._now = datetime(2026, 12, 11, 9, 0, 30, tzinfo=e.tz)
    e.phase.value = "OPENING"
    e.price = 80_800.0
    asyncio.run(s.tick())
    assert pb["qty"] == 0 and s.round_trips() == 1
    assert s.st["trades"][-1][6] > 0.009                                 # +1% - 비용


def test_below_average_skips_the_night(tmp_path):
    e = Eng(datetime(2026, 12, 10, 15, 22), "CLOSING_AUCTION", price=60_000.0)
    s = _sleeve(tmp_path, e)
    asyncio.run(s.tick())
    assert s.st["paper"]["qty"] == 0 and "쉼" in s.st["note"]


def test_live_promotion_then_auction_orders_wait_for_auction(tmp_path):
    e = Eng(datetime(2026, 12, 10, 15, 22), "CLOSING_AUCTION")
    s = _sleeve(tmp_path, e)
    s.st["valid"] = {"ok": True, "why": "통과", "rule": {}, "at": 1}
    s.st["paper"].update(started="2026-12-01", cash=2_000_000, start=2_000_000)
    s.st["trades"] = [["2026-12-0%d" % i, "paper", O.SYM, "SELL", 1, 1.0, 0.001] for i in (2, 3, 4)]
    asyncio.run(s.tick())
    assert s.st["mode"] == "live"
    assert e.trades and e.trades[0][0] == "BUY" and e.trades[0][2] == 660           # 단일가 끝까지 기다림
    assert e.trades[0][1] * 80_000 <= s.budget()
    e._now = datetime(2026, 12, 11, 8, 46, tzinfo=e.tz)
    e.phase.value = "PREOPEN"
    asyncio.run(s.tick())
    assert e.trades[-1][0] == "SELL" and e.trades[-1][2] == 660 and s.st["live"]["qty"] == 0


def test_demote_when_main_not_live(tmp_path):
    e = Eng(datetime(2026, 12, 10, 11, 0), "TRADING")
    s = _sleeve(tmp_path, e, live=False)
    s.st["mode"] = "live"
    asyncio.run(s.tick())
    assert s.st["mode"] == "paper" and "실거래가 아님" in s.st["why"]


def test_live_paper_fills_whole_order_when_price_trades_through_limit():
    """12-10: 미국 실시간 틱이 1~2주짜리라 SH 40주 지정가 매수가 1주만 찼다. 내 값보다 낮게 체결이 찍히면 다 찬 것."""
    from broker.paper_broker import PaperBroker
    from config.settings import Settings
    from core.models import OrderType, Side, Tick
    s = Settings()
    s.market = "US"
    s.apply_market_defaults()
    clock = SimpleNamespace(now=lambda: datetime(2026, 12, 9, 11, 35))
    for through, want in ((True, 40), (False, 1)):
        pb = PaperBroker(s, clock, cash=10_000, through_full=through)
        oid = asyncio.run(pb.place_order("c1", "SH", Side.BUY, 40, OrderType.LIMIT, 34.26))
        pb.orders[oid].fresh = False
        pb.on_market_tick(Tick(symbol="SH", price=34.25, volume=2, ts=clock.now()))
        assert pb.holdings["SH"].qty == want


def test_kosdaq_sleeve_is_separate(tmp_path):
    e = Eng(datetime(2026, 12, 10, 15, 22), "CLOSING_AUCTION")
    a = _sleeve(tmp_path, e)
    r = a.r
    b = O.OvernightSleeve(r, tmp_path, **O.KQ)
    b.closes = [70_000.0] * 160

    async def no_refresh(main, force=False):
        return None
    b.refresh = no_refresh
    asyncio.run(a.tick())
    asyncio.run(b.tick())
    assert (tmp_path / "overnight.json").exists() and (tmp_path / "overnight_kq.json").exists()
    assert a.st["trades"][-1][2] == "069500" and b.st["trades"][-1][2] == "229200"
    assert b.st["share"] == 0.15 and b.view()["name"] == "KODEX 코스닥150"
