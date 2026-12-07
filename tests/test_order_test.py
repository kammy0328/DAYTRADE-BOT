"""설정 → 주문 테스트: 1주 시장가 매수 후 바로 매도. 봇 장부에 안 남고, 잔고 대조에서 빠진다."""
import pytest

from broker.base_client import BrokerError, StockInfo
from broker.toss_client import TossClient
from core.clock import Phase
from core.models import BrokerOrderUpdate, Side


class FakeToss(TossClient):
    def __init__(self, fail_sell=False):           # 네트워크 없이 주문 흐름만 흉내
        self.orders, self.placed, self.fail_sell = {}, [], fail_sell

    async def get_stocks(self, symbols):
        return {s: StockInfo(s, "KODEX 인버스", "KOSPI", "ETF", True) for s in symbols}

    async def get_buying_power(self, market="KR"):
        return 100_000.0

    async def get_orderbook(self, symbol):
        return {"ask": 1305.0, "bid": 1300.0}

    async def place_order(self, client_id, symbol, side, qty, order_type, price):
        if side == Side.SELL and self.fail_sell:
            raise BrokerError(400, "order-rejected", "거부")
        oid = f"o{len(self.placed)}"
        self.placed.append((symbol, side, qty, order_type.value))
        px = 1305.0 if side == Side.BUY else 1300.0
        self.orders[oid] = BrokerOrderUpdate(oid, symbol, side, "FILLED", qty, qty, px, commission=0.2)
        return oid

    async def get_order(self, broker_id):
        return self.orders[broker_id]


@pytest.fixture
def data_dir(tmp_path, monkeypatch):
    import backtest.auto_tune as at, backtest.walkforward as wf, config.settings as cs
    for mod in (at, wf, cs):
        monkeypatch.setattr(mod, "DATA_DIR", tmp_path)
    return tmp_path


@pytest.fixture
def live_engine(settings, data_dir):
    from engine import Engine
    settings.mode = "demo"
    e = Engine(settings)
    e.mode = "live"
    e.trading = e.md = FakeToss()
    e.phase = Phase.TRADING
    yield e
    e.db.close()


async def test_test_order_buys_then_sells_one_share(live_engine):
    e = live_engine
    r = await e.command("test_order")
    assert r["ok"], r
    assert e.trading.placed == [("114800", Side.BUY, 1, "MARKET"), ("114800", Side.SELL, 1, "MARKET")]
    assert r["buy"] == 1305.0 and r["sell"] == 1300.0 and abs(r["net"] - (-5.4)) < 1e-9
    assert not e.pf.positions and not e.pf.trades           # 봇 손익·장부에는 안 남음
    assert "114800" in e.rec.ignore                         # 잠시 잔고 대조에서 제외


async def test_test_order_refuses_outside_live_or_hours(live_engine):
    e = live_engine
    e.phase = Phase.AFTER
    assert not (await e.command("test_order"))["ok"]
    e.phase = Phase.TRADING
    e.mode = "paper"
    r = await e.command("test_order")
    assert not r["ok"] and "실거래" in r["msg"]


async def test_failed_sell_leaves_share_as_user_holding(live_engine):
    e = live_engine
    e.trading = e.md = FakeToss(fail_sell=True)
    r = await e.command("test_order")
    assert not r["ok"] and r["stage"] == "sell"
    assert e.pf.baseline.get("114800") == 1                 # 남은 1주는 봇이 인수·매도하지 않음
