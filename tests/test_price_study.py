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


def _momo(n=260, seed=1):
    """추세가 이어지는 종목 (오르든 내리든 며칠 같은 방향): 저점 이탈 뒤 더 빠지는 경향."""
    rnd = random.Random(seed)
    px, rows, drift = 100.0, [], 0.0
    t0 = datetime(2026, 1, 1)
    for i in range(n):
        drift = 0.85 * drift + rnd.gauss(0, 0.006)
        o = px
        c = px * (1 + drift + rnd.gauss(0, 0.01))
        rows.append({"t": t0 + timedelta(days=i), "o": o, "h": max(o, c) * 1.005, "l": min(o, c) * 0.995, "c": c, "v": 1e6})
        px = c
    return rows


def test_stop_study_momentum_says_cut_meanrev_says_hold():
    mo = ps.study_stop({str(i): _momo(seed=i) for i in range(40)})
    mr = ps.study_stop({str(i): _series("mr", n=260, seed=i) for i in range(40)})
    assert mo["low20"]["verdict"] == "손절" and mo["low20"]["vs_base"] < 0
    assert mr["low20"]["verdict"] in ("버팀", "차이 없음") and mr["low20"].get("vs_base", 0) > mo["low20"]["vs_base"]


def test_stop_eval_verdicts():
    rows = _momo(seed=7)
    p = ps._prep(rows)
    # 마지막 날을 강제로 20일 저점 아래로
    rows[-1] = {**rows[-1], "c": min(r["l"] for r in rows[-21:-1]) * 0.97, "l": min(r["l"] for r in rows[-21:-1]) * 0.96}
    glob = {"low20": {"verdict": "손절", "vs_base": -0.02, "t": -3.1, "n": 500}}
    ev = ps.stop_eval(rows, glob, held_avg=rows[-1]["c"] * 1.02)
    assert ev["verdict"] == "손절 신호" and any(x["k"] == "low20" for x in ev["on"])
    assert ps.stop_eval(rows, None)["verdict"] == "검증 전"
    calm = _series("mr", n=200, seed=2)
    ev2 = ps.stop_eval(calm, {"low20": {"verdict": "손절"}}, held_avg=calm[-1]["c"] * 2, stop_pct=0.1)
    assert ev2["below_stop"] and ev2["verdict"] in ("손절선 아래", "손절 신호")


def test_add_study_and_eval():
    mo = ps.study_add({str(i): _momo(seed=i) for i in range(40)}, "KR")
    assert mo["low20"]["verdict"] == "나빴음"                    # 추세가 이어지면 저점 이탈 뒤 더 사는 건 손해
    rows = _momo(seed=7)
    rows[-1] = {**rows[-1], "c": min(r["l"] for r in rows[-21:-1]) * 0.97, "l": min(r["l"] for r in rows[-21:-1]) * 0.96}
    c = rows[-1]["c"]
    ev = ps.add_eval(rows, mo, held_avg=c * 1.2, qty=100, add_price=c)
    assert ev["verdict"] == "비추천" and any(x["k"] == "low20" for x in ev["on"])
    s1 = ev["sims"][1]                                          # 지금만큼 더 사면 평균이 중간으로
    assert s1["qty"] == 100 and abs(s1["avg"] - c * 1.1) < 1e-6 and s1["need"] < ev["sims"][0]["need_before"]
    assert ps.add_eval(rows, mo, held_avg=c * 0.9, qty=10)["verdict"] == "물타기 아님"
    assert ps.add_eval(rows, mo, held_avg=c * 1.2, qty=10, stop_verdict="손절 신호")["verdict"] == "비추천"
    assert ps.add_eval(rows, None, held_avg=c * 1.2, qty=10)["verdict"] == "검증 전"


def test_pick_requires_both_regimes():
    tbl = {"now": {"mean": 0}, "bb": {"mean": 0.02, "vs_now": 0.03, "t": 5, "vs_up": -0.01, "vs_dn": 0.06},
           "atr1": {"mean": 0.01, "vs_now": 0.01, "t": 3, "vs_up": 0.005, "vs_dn": 0.012}}
    assert ps._pick(tbl) == "atr1"
    tbl["atr1"]["vs_up"] = -0.001
    assert ps._pick(tbl) == "now"


def test_study_many_reports_regime_and_version():
    r = ps.study_many({str(i): _series("mr", seed=i) for i in range(30)}, "KR")
    assert r["ver"] == ps.STUDY_VER and r["regime"]["days"] > 0
    assert "vs_up" in r["buy"]["atr1"] and "vs_up" in r["stop"]["low20"] or r["stop"]["low20"]["verdict"] == "모름"
