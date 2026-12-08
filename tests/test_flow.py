"""수급(외국인·기관·프로그램 순매수) 조회: 오늘 기록만 쓰고, 장중에 비어 있는 칸은 None."""
import asyncio
from datetime import datetime

from broker.toss_client import TossClient
from core.market import MARKETS


class Fake(TossClient):
    def __init__(self, inv, prog):
        self.inv, self.prog, self.calls = inv, prog, []

    async def _request(self, method, path, group, **kw):
        self.calls.append((path, group))
        return self.inv if path.endswith("investor-trading") else self.prog


TODAY = datetime.now(MARKETS["KR"].tz).date().isoformat()


def test_flow_today_intraday():
    inv = {"records": [{"date": TODAY, "updatedAt": "x", "individual": None, "foreigner": {"netBuyVolume": "12000"},
                        "institution": {"netBuyVolume": -2000, "breakdown": None}}]}
    prog = {"records": [{"date": TODAY, "arbitrage": {"netBuyVolume": 100}, "nonArbitrage": {"netBuyVolume": 3400}}]}
    f = Fake(inv, prog)
    r = asyncio.run(f.get_flow("058850"))
    assert r["foreigner"] == 12000 and r["institution"] == -2000 and r["program"] == 3500
    assert {g for _, g in f.calls} == {"STOCK_TRADING_TREND"}


def test_flow_ignores_yesterday():
    old = {"records": [{"date": "2000-01-03", "foreigner": {"netBuyVolume": 5}}]}
    assert asyncio.run(Fake(old, {"records": []}).get_flow("005930")) is None
