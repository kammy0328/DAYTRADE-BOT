"""전체 자산 기록: 입출금은 빼고 투자로 불어난 돈만 센다."""
from datetime import datetime, timezone
from types import SimpleNamespace as NS

import pytest

from execution.asset_track import AssetTracker, split_change


def snap(total, holds=None, usd=0.0, fx=None):
    return {"total": total, "holds": holds or {}, "usd": usd, "fx": fx}


def test_deposit_is_not_gain():
    g, f = split_change(snap(1_000_000), snap(2_000_000), 0)
    assert g == 0 and f == 1_000_000


def test_price_move_is_gain_and_new_shares_count_from_cost():
    prev = snap(2_000_000, {"KR:A": [100, 10_000, 9_000]})
    cur = snap(2_100_000 - 90_000 + 9 * 10_500, {"KR:A": [109, 10_500, 9_400]})   # +500원 × 100주, 9주 더 삼
    g, f = split_change(prev, cur, 0)
    assert g == pytest.approx(100 * 500 + 9 * (10_500 - 9_400)) and f == pytest.approx(cur["total"] - 2_000_000 - g)


def test_fx_and_bot_profit_are_gain():
    prev = snap(1_000 * 1_400, usd=1_000, fx=1_400)
    cur = snap(1_030 * 1_450, usd=1_030, fx=1_450)                  # 봇이 $30 벌고 환율 +50원
    g, f = split_change(prev, cur, 30 * 1_450)
    assert g == pytest.approx(1_000 * 50 + 30 * 1_450) and f == 0


def test_small_residual_is_not_a_deposit():
    g, f = split_change(snap(10_000_000), snap(9_997_000), 0)       # 수수료 3,000원
    assert f == 0 and g == -3_000


def _eng(market, cash, holds, at, fx=None, trades=()):
    acct = {"stock_cash": cash, "stock_holds": holds, "stock_at": at, "buying_power": cash}
    db = NS(_query=lambda sql, args: [{"exit_time": t, "net": n} for t, n in trades])
    return NS(mode="live", market=market, account=acct, fx_krw=fx, pf=NS(positions={}), om=NS(active_orders=lambda: []), db=db)


def test_tracker_chain_with_deposit_and_twr(tmp_path, caplog):
    caplog.set_level("INFO")                       # 로그 문구를 실제로 만들어 본다 (12-09: 잘못된 % 서식으로 기록이 멈춤)
    t0 = datetime(2026, 12, 9, 7, 0, tzinfo=timezone.utc).timestamp()
    iso = lambda t: datetime.fromtimestamp(t, timezone.utc).isoformat()   # noqa: E731
    tr = AssetTracker(tmp_path)
    kr = _eng("KR", 5_000_000, {"A": (10, 100_000, 100_000)}, iso(t0))
    us = _eng("US", 1_000, {}, iso(t0), fx=1_400)
    assert tr.update({"KR": kr, "US": us}, now=t0)                       # 시작: 500만 + 100만 + 140만
    assert tr.view()["start_total"] == pytest.approx(7_400_000)
    t1 = t0 + 3600                                                     # 주가 +10%, 100만원 입금
    kr.account.update({"stock_cash": 6_000_000, "stock_holds": {"A": (10, 110_000, 100_000)}, "stock_at": iso(t1)})
    us.account["stock_at"] = iso(t1)
    assert tr.update({"KR": kr, "US": us}, now=t1)
    v = tr.view()
    assert v["gain"] == pytest.approx(100_000) and v["flow"] == pytest.approx(1_000_000)
    assert any("입출금" in r.getMessage() for r in caplog.records)    # 서식 오류 없이 만들어져야 함
    assert v["twr"] == pytest.approx(100_000 / 7_400_000)
    assert v["principal"] == pytest.approx(8_400_000) and v["total"] == pytest.approx(8_500_000)
    kr.pf.positions = {"B": object()}                                  # 봇이 들고 있으면 기준점을 찍지 않는다
    kr.account["stock_at"] = us.account["stock_at"] = iso(t1 + 7200)
    assert not tr.update({"KR": kr, "US": us}, now=t1 + 7200)
    assert AssetTracker(tmp_path).view()["gain"] == pytest.approx(100_000)   # 파일로 남는다
