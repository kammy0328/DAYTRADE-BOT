"""12-29: 가상 체결 모델 2. 실거래와 같은 신호로 산 13건을 맞춰 보니 가상 쪽이 늘 후했다
(매수는 매도호가에 사야 하는데 마지막 가격에, 기다리던 지정가는 더 좋은 가격에 쳐줌)."""
import json
from datetime import datetime, timedelta

import pytest

from broker.paper_broker import BOOK_FRESH_S, FILL_MODEL, PaperBroker
from core.clock import KST, SimClock
from core.models import OrderType, Side, Tick

SYM = "005930"                                                 # 10,000원대 = 10원 한 틱


def _broker(settings, clock, **kw):
    b = PaperBroker(settings, clock, cash=50_000_000, **kw)
    ups = []
    b.on_order_update = ups.append
    return b, ups


def _tick(b, clock, px, vol=1000):
    b.on_market_tick(Tick(SYM, float(px), vol, clock.now()))


def _px(b, oid):
    o = b.orders[oid]
    return o.fill_amount / o.filled if o.filled else None


async def _place(b, side, lim, qty=10, typ=OrderType.LIMIT):
    return await b.place_order("c%d" % len(b.orders), SYM, side, qty, typ, lim)


@pytest.fixture
def rt(settings, clock):
    b, _ = _broker(settings, clock, through_full=True)
    _tick(b, clock, 10_000)
    return b


async def test_marketable_buy_pays_the_ask_and_sell_gets_the_bid(rt, clock):
    rt.note_book(SYM, 10_010, 10_000)
    buy = await _place(rt, Side.BUY, 10_020)
    assert _px(rt, buy) == 10_010                              # 예전: 마지막 체결가 10,000 에 쳐줬음
    sell = await _place(rt, Side.SELL, 9_990)
    assert _px(rt, sell) == 10_000


async def test_limit_below_the_ask_waits_then_fills_at_its_own_price(rt, clock):
    rt.note_book(SYM, 10_010, 10_000)
    o = await _place(rt, Side.BUY, 10_000)
    assert _px(rt, o) is None                                  # 매도호가에 닿지 않음
    _tick(rt, clock, 9_950)
    assert _px(rt, o) == 10_000                                # 가격이 지나가도 9,950 이 아니라 내 지정가


async def test_without_a_book_the_last_trade_side_is_used(rt, clock):
    _tick(rt, clock, 10_010)                                   # 올라서 체결 = 매도호가 쪽
    assert _px(rt, await _place(rt, Side.BUY, 10_050)) == 10_010
    _tick(rt, clock, 10_000)                                   # 내려서 체결 = 매수호가 쪽 → 매도호가는 한 틱 위
    assert _px(rt, await _place(rt, Side.BUY, 10_050)) == 10_010
    assert _px(rt, await _place(rt, Side.SELL, 9_900)) == 10_000


async def test_old_book_is_not_trusted(settings):
    now = [datetime(2026, 12, 28, 10, 0, tzinfo=KST)]
    clk = SimClock(now[0], manual=True)
    b, _ = _broker(settings, clk, through_full=True)
    _tick(b, clk, 10_000)
    b.note_book(SYM, 10_500, 10_400)
    clk.set(now[0] + timedelta(seconds=BOOK_FRESH_S + 1))
    assert _px(b, await _place(b, Side.BUY, 10_050)) == 10_010


async def test_crossed_or_empty_book_is_ignored(rt):
    rt.note_book(SYM, 9_990, 10_000)
    rt.note_book(SYM, 0, 10_000)
    assert SYM not in rt._books


async def test_replay_round_trip_costs_one_tick(settings, clock):
    b, _ = _broker(settings, clock, participation=0.3)
    _tick(b, clock, 10_000, vol=100_000)
    assert _px(b, await _place(b, Side.BUY, 10_050)) == 10_005
    assert _px(b, await _place(b, Side.SELL, 9_900)) == 9_995
    assert _px(b, await _place(b, Side.BUY, 10_000)) == 10_000  # 지정가보다 비싸게 사지는 않는다


async def test_replay_fill_at_placement_is_limited_by_volume(settings, clock):
    b, _ = _broker(settings, clock, participation=0.3)
    _tick(b, clock, 10_000, vol=10)
    o = await _place(b, Side.BUY, 10_050, qty=100)
    assert b.orders[o].filled == 3


async def test_replay_rest_of_a_crossing_order_fills_near_the_market_not_at_the_cap(settings, clock):
    b, _ = _broker(settings, clock, participation=0.3)
    _tick(b, clock, 10_000, vol=10)
    buy = await _place(b, Side.BUY, 10_200, qty=100)                 # 상한은 넉넉한 지정가
    _tick(b, clock, 10_020, vol=100_000)
    assert b.orders[buy].filled == 100
    assert abs(_px(b, buy) - (3 * 10_005 + 97 * 10_025) / 100) < 1e-6  # 나머지도 시세 + 반 틱 (10,200 이 아님)
    _tick(b, clock, 10_020, vol=10)
    sell = await _place(b, Side.SELL, 9_800, qty=100)
    _tick(b, clock, 10_000, vol=100_000)
    assert abs(_px(b, sell) - (3 * 10_015 + 97 * 9_995) / 100) < 1e-6


def test_stage_count_restarts_when_the_fill_model_changes(tmp_path):
    from execution.paper_stage import DEFAULT_SINCE, market_stage, note_fill_model, start_day
    from storage.logger_db import LoggerDB
    from tools import paper_progress as pp
    db = LoggerDB(str(tmp_path / "daytrade.sqlite3"), "paper")
    try:
        for d, net in (("2026-12-28", 50_000.0), ("2026-12-30", -1_000.0)):
            db._exec("INSERT INTO trades(day, mode, net) VALUES(?,?,?)", (d, "paper", net))
        db._exec("INSERT INTO orders(client_id, day, mode) VALUES('z','2026-12-22','live')")
        assert start_day(db) == DEFAULT_SINCE and market_stage(db, 10_000_000)["trades"] == 2
        assert note_fill_model(db, FILL_MODEL, "2026-12-30")
        assert not note_fill_model(db, FILL_MODEL, "2026-12-31")            # 껐다 켤 때마다 다시 시작하지 않는다
        r = market_stage(db, 10_000_000)
        assert r["trades"] == 1 and r["return_pct"] < 0                     # 후하게 쳐준 12-28 은 빼고 센다
        t = pp.check_market(tmp_path, "KR", DEFAULT_SINCE)
        assert (t["trades"], t["since"], t["stage"]) == (1, "2026-12-30", r["stage"])
    finally:
        db.close()


def _pairs(n, gap):
    rows = []
    for i in range(n):
        t = f"2026-12-30T09:{10 + i:02d}:00+09:00"
        rows += [{"mode": "live", "symbol": f"S{i}", "entry_time": t, "entry_price": 10_000 + gap, "exit_price": 10_000},
                 {"mode": "paper", "symbol": f"S{i}", "entry_time": t, "entry_price": 10_000, "exit_price": 10_000}]
    return rows


def test_calibration_drops_history_measured_with_the_old_model(tmp_path, monkeypatch):
    import backtest.auto_tune as at
    import config.settings as cs
    for m in (at, cs):
        monkeypatch.setattr(m, "DATA_DIR", tmp_path)
    p = tmp_path / "exec_calib_kr.json"
    old = [{"day": f"2026-12-{d:02d}", "pen_used": 0, "n": 20, "gap": 3.0} for d in range(9, 15)]
    p.write_text(json.dumps({"penalty_ticks": 0, "paper_history": old, "paper_n": 120, "paper_pen": 0}), encoding="utf-8")

    class DB:
        def _query(self, sql, args=()):
            return _pairs(5, 0)                                 # 새 방식으로는 실거래와 차이 없음
    out = at.calibrate_from_paper("KR", DB(), "2026-12-30")
    c = json.loads(p.read_text(encoding="utf-8"))
    assert [h["day"] for h in c["paper_history"]] == ["2026-12-30"]
    assert out["penalty_ticks"] == 0                            # 옛 차이(3틱)로 새 방식에 벌점을 또 얹지 않는다
    at.calibrate_from_paper("KR", DB(), "2026-12-31")
    assert len(json.loads(p.read_text(encoding="utf-8"))["paper_history"]) == 2   # 같은 방식끼리는 쌓인다
