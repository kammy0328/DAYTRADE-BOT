"""적정 매수가·추천 매도가: 방법별 가상 매매, 전체 검증에서 고르기, 추천 내용."""
import math
import random
from datetime import datetime, timedelta

from execution import price_study as ps


def _series(kind, n=220, seed=1):
    rnd = random.Random(seed)
    px, rows = 100.0, []
    t0 = datetime(2026, 3, 1)
    for i in range(n):
        if kind == "trend":
            drift = 0.004
        else:                               # 평균 회귀: 100 주변을 출렁
            drift = -0.15 * (px - 100) / 100
        o = px
        c = px * (1 + drift + rnd.gauss(0, 0.02))
        h, l = max(o, c) * (1 + abs(rnd.gauss(0, 0.01))), min(o, c) * (1 - abs(rnd.gauss(0, 0.01)))
        rows.append({"t": t0 + timedelta(days=i), "o": o, "h": h, "l": l, "c": c, "v": 1e6})
        px = c
    return rows


def test_sim_buy_fill_and_miss():
    rows = [{"o": 100, "h": 101, "l": 99, "c": 100} for _ in range(70)]
    p = ps._prep(rows)
    assert ps.sim_buy(p, 40, "now") is not None
    assert ps.sim_buy(p, 40, "atr1") == 0.0                 # 99 아래로 안 내려가 못 삼
    assert ps.sim_buy(p, 60, "now") is None                 # 뒤 자료 부족


def test_mean_reverting_favors_limits_trend_favors_now():
    mr = ps.study_many({str(i): _series("mr", seed=i) for i in range(40)}, "KR")
    tr = ps.study_many({str(i): _series("trend", seed=i) for i in range(40)}, "KR")
    assert mr["buy"]["atr1"]["vs_now"] > 0 and mr["best_buy"] != "now"
    assert tr["buy"]["atr1"]["vs_now"] < 0 and tr["best_buy"] == "now"


def test_recommend_uses_global_winner_and_sell_for_held():
    rows = _series("mr", seed=3)
    glob = {"symbols": 200, "best_buy": "atr1", "best_sell": "atr1", "buy": {"atr1": {"mean": 0.01, "vs_now": 0.004, "fill": 0.5}},
            "sell": {"atr1": {"mean": 0.005}}, "at": "2026-12-11T16:00"}
    r = ps.recommend(rows, "KR", glob, held_avg=90.0)
    p = ps._prep(rows)
    assert r["src"] == "전체" and abs(r["buy_price"] - ps.buy_level(p, p["n"] - 1, "atr1")) < 1e-9
    assert r["sell_price"] > r["close"] and r["held_avg"] == 90.0
    assert len(r["buy"]) == len(ps.BUY_METHODS) and len(r["sell"]) == len(ps.SELL_METHODS)


def test_recommend_without_global_uses_own_and_short_data():
    r = ps.recommend(_series("mr", seed=5), "KR", None)
    assert r["src"] == "종목" and r["best_buy"] in ps.BUY_METHODS
    assert "error" in ps.recommend(_series("mr", n=30), "KR", None)


def test_search_stocks_ranks_exact_and_prefix():
    import asyncio
    from datetime import date
    from types import SimpleNamespace

    import engine as E
    from broker.toss_client import TossClient

    class _Md(TossClient):
        def __init__(self):
            pass

        async def _request(self, *a, params=None, **k):
            if params["market"] == "KOSPI":
                return [{"symbol": "005930", "name": "삼성전자", "securityType": "STOCK"},
                        {"symbol": "005935", "name": "삼성전자우", "securityType": "STOCK"},
                        {"symbol": "028260", "name": "삼성물산", "securityType": "STOCK"}]
            return [{"symbol": "035720", "name": "카카오", "securityType": "STOCK"}]
    e = SimpleNamespace(md=_Md(), market="KR", day=date(2026, 12, 11), scanner=SimpleNamespace(info={}))
    e.search_stocks = E.Engine.search_stocks.__get__(e)
    r = asyncio.run(e.search_stocks("삼성전자"))
    assert [x["symbol"] for x in r["items"]] == ["005930", "005935"]
    assert asyncio.run(e.search_stocks("0357"))["items"][0]["name"] == "카카오"
    assert asyncio.run(e.search_stocks("물산"))["items"][0]["symbol"] == "028260"
