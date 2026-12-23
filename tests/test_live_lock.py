"""실거래 잠금: 켜져 있으면 실제 매수가 어디서도 나가지 않고, 매도·취소·가상 매매는 그대로다.

매수 경로마다 '잠금이면 안 나감'과 '풀면 나감'(대조)을 같이 본다. 대조가 있어야 테스트가 경로를 실제로 지나간 것이 확인된다.
"""
import asyncio
import json
from datetime import datetime
from types import SimpleNamespace

import pytest

from broker.base_client import BrokerError
from broker.toss_client import TossClient
from coin.upbit import Upbit, UpbitError
from core import live_lock as LL
from core.clock import Phase
from core.models import EntrySignal, ExitReason, OrderType, Position, Purpose, Side
from tests.test_order_test import data_dir  # noqa: F401
from tests.toss_fake import FakeSession, toss


@pytest.fixture
def lock(_unlocked):
    _unlocked.on = True
    return _unlocked


# ------------------------------------------------------------------ 상태
def test_default_is_locked_and_state_survives_restart(tmp_path):
    p = tmp_path / "live_lock.json"
    assert LL.LiveLock(p).on                                   # 파일이 없으면(업데이트 직후) 잠금
    a = LL.LiveLock(p)
    assert a.unlock() and not LL.LiveLock(p).on                # 끈 것도 유지
    assert a.lock() and LL.LiveLock(p).on


@pytest.mark.parametrize("body", ["", "{", "[]", "null", '{"on": 0}', '{"on": "false"}', '{"at": 1}', "\x00\xff"])
def test_broken_file_means_locked(tmp_path, body):
    p = tmp_path / "live_lock.json"
    p.write_text(body, encoding="utf-8")
    assert LL.LiveLock(p).on


def test_unlock_that_cannot_be_saved_stays_locked(tmp_path, monkeypatch):
    lk = LL.LiveLock(tmp_path / "live_lock.json")

    def fail(*a):
        raise OSError("disk")
    monkeypatch.setattr(lk, "_save", fail)
    assert not lk.unlock() and lk.on
    (tmp_path / "live_lock.json").write_text('{"on": false}', encoding="utf-8")
    assert lk.lock() and LL.LiveLock(tmp_path / "live_lock.json").on      # 저장이 안 되면 예전 '해제' 기록을 지워서라도 잠금


def test_app_instance_uses_user_data_folder(tmp_path, monkeypatch):
    import config.settings as cs
    monkeypatch.setattr(cs, "DATA_DIR", tmp_path)
    LL.set_instance(None)
    assert LL.live_lock().on and LL.live_lock().path == tmp_path / "live_lock.json"


# ------------------------------------------------------------------ 맨 아래: 토스·업비트로 나가는 요청
async def test_toss_blocks_every_buy_request_but_not_sells(settings, lock):
    c, ses = toss(settings)
    for t, px in ((OrderType.MARKET, None), (OrderType.LIMIT, 1000)):
        with pytest.raises(BrokerError) as e:
            await c.place_order("a", "005930", Side.BUY, 1, t, px)
        assert e.value.code == LL.CODE and not e.value.is_reject and e.value.status != 0     # '주문 거부 연속'으로 세지 않음
    for path, body in (("/api/v1/orders", {"side": "BUY"}),
                       ("/api/v1/conditional-orders", {"first": {"orderSide": "BUY"}})):
        with pytest.raises(BrokerError):
            await c._request("POST", path, "ORDER", body=body, account=True)
    assert ses.sent("POST") == []
    # 매도·매도 정정·취소·서버 비상 손절·계좌 조회는 그대로
    sid = await c.place_order("b", "005930", Side.SELL, 1, OrderType.LIMIT, 1000)
    sid = await c.modify_order(sid, 1, OrderType.MARKET, None, symbol="005930")
    await c.cancel_order(sid)
    cid = await c.place_stop_conditional("c", "005930", 1, 900, "2026-12-31")
    await c.cancel_conditional(cid)
    await c.get_holdings()
    await c.get_buying_power()
    assert len(ses.sent("POST")) == 4 and len(ses.sent("DELETE")) == 1
    lock.on = False
    assert await c.place_order("d", "005930", Side.BUY, 1, OrderType.MARKET, None)
    assert ses.sent("POST")[-1][1]["side"] == "BUY"


async def test_open_buy_cannot_be_modified_after_locking(settings, _unlocked):
    c, ses = toss(settings)
    bid = await c.place_order("a", "005930", Side.BUY, 1, OrderType.LIMIT, 1000)
    bid2 = await c.modify_order(bid, 1, OrderType.LIMIT, 1010, symbol="005930")
    _unlocked.on = True
    n = len(ses.sent("POST"))
    with pytest.raises(BrokerError):
        await c.modify_order(bid2, 1, OrderType.MARKET, None, symbol="005930")
    assert len(ses.sent("POST")) == n
    await c.cancel_order(bid2)                                 # 취소는 된다


async def test_lock_turned_on_while_a_buy_waits_in_the_rate_limiter(settings, _unlocked):
    c, ses = toss(settings)

    async def slow(group, prio):
        if group == "ORDER":
            _unlocked.on = True                                # 한도를 기다리는 사이 사용자가 잠금
    c.limiter.acquire = slow
    with pytest.raises(BrokerError):
        await c.place_order("a", "005930", Side.BUY, 1, OrderType.MARKET, None)
    assert ses.sent("POST") == []


async def test_upbit_blocks_buy_only(lock):
    u = Upbit("a" * 30, "s" * 30)
    u._s = ses = FakeSession()
    with pytest.raises(UpbitError):
        await u.buy_krw("KRW-BTC", 10_000)
    assert ses.calls == []
    await u.sell_volume("KRW-BTC", 0.001)
    await u.accounts()
    assert [b["side"] for m, _, b in ses.calls if m == "POST"] == ["ask"]
    lock.on = False
    await u.buy_krw("KRW-BTC", 10_000)
    assert ses.calls[-1][2]["side"] == "bid"


# ------------------------------------------------------------------ 단타 엔진
@pytest.fixture
def live(settings, data_dir):  # noqa: F811
    """진짜 TossClient(가짜 네트워크)로 도는 실거래 엔진."""
    from engine import Engine
    settings.mode = "live"
    settings.risk.capital_max = False
    c, ses = toss(settings)
    e = Engine(settings, md=c, trading=c)
    e.phase = Phase.TRADING
    e.risk.manual_pause = False
    e.ses = ses
    e.om.get_book = None

    async def ok(*a, **k):
        return None
    e.scanner.refresh_warnings = ok
    e.scanner.entry_block_reason = lambda *a: ""
    e._rank_block = lambda s: ""
    e._flow_ok = lambda: False
    e.last_price = e.om.last_price = lambda s: 10_000.0
    yield e
    e.db.close()


def _buys(ses):
    return [b for _, b in ses.sent("POST") if (b or {}).get("side") == "BUY"]


def _sells(ses):
    return [b for _, b in ses.sent("POST") if (b or {}).get("side") == "SELL"]


async def test_day_trade_entry(live, lock):
    sig = EntrySignal("005930", 10_000.0, 9_800.0, "돌파", 1.0, 50.0)
    await live._try_entry(sig)
    assert _buys(live.ses) == [] and not live.om.active_orders()
    assert live.risk.entry_block("005930", Phase.TRADING, False) == LL.REASON
    assert await live.om.submit_entry(sig, 1, 9_800.0) is None         # 판단을 건너뛰고 주문 관리자를 바로 불러도
    assert _buys(live.ses) == [] and live.risk.consecutive_rejects == 0
    lock.on = False
    await live._try_entry(sig)
    assert len(_buys(live.ses)) == 1


async def test_inverse_and_bull_etf_entries(live, lock):
    calls = []

    async def spy(sig):
        calls.append(sig.symbol)
    live._try_entry = spy
    r = live.s.regime
    r.inverse_symbols, r.inverse_mode, r.inverse_wait_min, r.inverse_min_drop = ["114800"], "hold", 0, 0.0
    r.inverse_max_vwap_ext = 0.0
    r.bull_symbols, r.bull_wait_min = ["122630"], 0
    live.regime = SimpleNamespace(locked=True, lock_reason="급락", strong=lambda: "강세", indices={})
    ser = SimpleNamespace(seeded=True, atr=lambda n: 50.0, vwap=None)
    live.candles = SimpleNamespace(series={"114800": ser, "122630": ser})
    live._past_entry_window = lambda: False
    await live._inverse_hold_tick()
    live.regime.locked = False
    await live._bull_hold_tick()
    assert calls == []
    lock.on = False
    await live._bull_hold_tick()
    live.regime.locked = True
    await live._inverse_hold_tick()
    assert calls == ["122630", "114800"]


async def test_order_test_saver_and_lane_buys(live, lock):
    r = await live.command("test_order")
    assert not r["ok"] and "잠금" in r["msg"] and "stage" not in r
    assert await live.lane_trade("102110", "BUY", 1, 10_000.0) == (0, 0.0, 0.0, LL.REASON)
    assert live.saver is not None
    # 12-23 사용자 '다시 사게 해': 장기 모으기는 잠금 예외 (단타가 정지 상태여도 산다)
    assert (await live._saver_buy("069500", 1, 10_000.0))[0] == 1
    assert [b["clientOrderId"][:4] for b in _buys(live.ses)] == ["sav-"]
    with pytest.raises(Exception):                                                        # 다른 매수는 맨 아래에서 계속 막힘
        await live.trading.place_order("dtb-x", "005930", Side.BUY, 1, OrderType.MARKET, None)
    assert len(_buys(live.ses)) == 1
    lock.on = False
    assert (await live.lane_trade("102110", "BUY", 1, 10_000.0))[0] == 1
    assert (await live.command("test_order"))["ok"]
    assert len(_buys(live.ses)) == 3


async def test_sells_and_server_stop_work_while_locked(live, lock):
    live.pf.positions["005930"] = Position("005930", "x", 3, 10_000.0, live.clock.now(), initial_qty=3, stop_price=9_800.0)
    await live._sync_catastrophe("005930")
    assert any("conditional" in p for p, _ in live.ses.sent("POST"))                       # 서버 비상 손절 등록
    o = await live.om.submit_exit("005930", 3, ExitReason.STOP_LOSS)
    assert o is not None and o.active and _sells(live.ses)[-1]["quantity"] == "3"
    assert (await live.lane_trade("102110", "SELL", 2, 10_000.0, "my"))[0] == 2            # 내 주식 매도·추세·밤사이 매도
    assert _buys(live.ses) == []


async def test_open_entry_is_cancelled_not_repriced(live, _unlocked):
    o = await live.om.submit_entry(EntrySignal("005930", 10_000.0, 9_800.0, "돌파", 1.0, 50.0), 1, 9_800.0)
    assert o.active and o.purpose == Purpose.ENTRY
    _unlocked.on = True
    await live.om.manage()
    assert o.cancel_requested and any(p.endswith("/cancel") for p, _ in live.ses.sent("POST"))
    assert not any(p.endswith("/modify") for p, _ in live.ses.sent("POST"))


async def test_status_is_visible_and_no_missed_alert(live, lock):
    s = live.snapshot(light=True)
    assert s["live_lock"]["on"] and s["risk"]["live_lock"] and "실거래 잠금" in s["sit"]["head"]
    live.s.notify.missed_alerts = True
    live._missed_alert("005930", "x", 1.0, LL.REASON, None)
    assert live.notifier.sent == []
    r = await live.command("unhalt")
    assert r["ok"] and r["locked"] and "실제로는 사지 않습니다" in r["msg"]
    from notify.telegram_control import TelegramControl
    tg = TelegramControl("t", "1", {"KR": live})
    assert "실거래 잠금" in tg.status_text() and "PC 앱 설정" in await tg._dispatch("/go")
    assert lock.on                                                                         # 텔레그램으로는 풀리지 않는다


# ------------------------------------------------------------------ 가상 매매는 그대로
async def test_paper_engines_keep_buying(settings, data_dir, lock):  # noqa: F811
    from config.settings import load_settings
    from engine import Engine
    c, ses = toss(settings)
    for i, var in enumerate(("paper", "cand", "penny")):
        s = load_settings("paper", market="KR", **({"lane": "penny"} if var == "penny" else {}))
        s.db_path = str(data_dir / f"{var}.sqlite3")
        e = Engine(s, md=c, shadow=True, variant=var)
        try:
            e.phase = Phase.TRADING
            e.om.get_book = None
            e.last_price = e.om.last_price = lambda x: 500.0
            assert not e.live_locked() and not e.snapshot(light=True)["risk"]["live_lock"]
            assert e.risk.entry_block("000100", Phase.TRADING, False) != LL.REASON
            o = await e.om.submit_entry(EntrySignal("000100", 500.0, 480.0, "돌파", 1.0, 5.0), 10, 480.0)
            assert o is not None and o.active, var
        finally:
            await e.stop()
            e.db.close()
    assert ses.sent("POST") == []


# ------------------------------------------------------------------ 동전주
class _Pen:
    def __init__(self, live, held=False):
        self.lane_live, self.mode = live, "live" if live else "paper"
        self.pf = SimpleNamespace(positions={"000100": 1} if held else {})
        self.om = SimpleNamespace(active_orders=lambda: [])
        self.s = SimpleNamespace(risk=SimpleNamespace(capital=500_000.0))
        self.phase, self._tune_task = SimpleNamespace(value="AFTER"), None
        import zoneinfo
        self.tz = zoneinfo.ZoneInfo("Asia/Seoul")
        self.clock = SimpleNamespace(now=lambda: datetime(2026, 12, 23, 16, 0, tzinfo=self.tz))
        self.db = SimpleNamespace(kv_get=lambda k, d=None: d, kv_set=lambda k, v: None, daily_summary=lambda n: [])

    def _is_market_hours(self):
        return False


@pytest.fixture
def penny(data_dir, monkeypatch):  # noqa: F811
    from execution import claims, penny_lane as PL
    monkeypatch.setattr("config.settings.DATA_DIR", data_dir)
    claims.set_instance(claims.Claims(None))
    (data_dir / "active_params_kr_penny.json").write_text(json.dumps({"proven": True}), encoding="utf-8")
    log = []

    async def start(self, m, live=False):
        self.engines[m] = _Pen(live, held=live and self._held_live(m))
        log.append(live)

    async def stop(self, m):
        self.engines.pop(m, None)
    monkeypatch.setattr(PL.PennyLanes, "start", start)
    monkeypatch.setattr(PL.PennyLanes, "stop", stop)
    r = SimpleNamespace(_shared=SimpleNamespace(trading_enabled=True), engines={"KR": SimpleNamespace(mode="live")}, assets=None)
    yield lambda: PL.PennyLanes(r, data_dir), log, claims.claims()
    claims.set_instance(None)


async def test_penny_does_not_promote_while_locked(penny, lock):
    make, log, _ = penny
    p = make()
    await p.ensure()
    await p.ensure()
    assert log == [False] and p.lane("KR")["mode"] == "paper" and "실거래 잠금" in p.lane("KR")["why"]
    lock.on = False
    await p.ensure()
    assert log == [False, True] and p.lane("KR")["mode"] == "live"


async def test_live_penny_goes_back_to_paper_without_cooldown(penny, _unlocked):
    make, log, _ = penny
    p = make()
    await p.ensure()
    await p.ensure()
    assert log[-1] is True
    _unlocked.on = True
    await p.ensure()
    assert log[-1] is False and p.lane("KR")["demoted_at"] is None            # 가상 기록이 바로 이어진다


async def test_live_penny_with_real_holding_is_managed_even_after_restart(penny, _unlocked):
    make, log, board = penny
    p = make()
    p.lane("KR")["mode"] = "live"
    board.claim("penny:KR", "KR", "000100")
    await p.ensure()
    assert log == [True]
    _unlocked.on = True
    await p.ensure()
    assert log == [True] and p.engines["KR"].lane_live                         # 보유가 있는 동안은 실거래 엔진이 계속 관리
    p2 = make()                                                                # 프로그램을 다시 켬 (mode 는 이미 paper 로 저장됨)
    assert p2.lane("KR")["mode"] == "paper"
    await p2.ensure()
    assert log[-1] is True and p2.engines["KR"].lane_live
    p2.engines["KR"].pf.positions.clear()                                      # 팔고 나면 가상으로
    board.release("penny:KR", "KR", "000100")
    await p2.ensure()
    assert log[-1] is False


async def test_live_penny_engine_cannot_buy_while_locked(settings, data_dir, penny, lock):  # noqa: F811
    from config.settings import load_settings
    from engine import Engine
    c, ses = toss(settings)
    s = load_settings("live", market="KR", lane="penny")
    s.db_path = str(data_dir / "pl.sqlite3")
    e = Engine(s, md=c, trading=c, shadow=True, variant="penny", lane_live=True)
    try:
        e.om.get_book = None
        e.last_price = e.om.last_price = lambda x: 500.0
        sig = EntrySignal("000100", 500.0, 480.0, "돌파", 1.0, 5.0)
        assert e.live_locked() and await e.om.submit_entry(sig, 1, 480.0) is None
        assert ses.sent("POST") == []
        lock.on = False
        assert await e.om.submit_entry(sig, 1, 480.0) is not None and len(_buys(ses)) == 1
    finally:
        await e.stop()
        e.db.close()


# ------------------------------------------------------------------ 중기 추세 · 밤사이 보유
def test_trend_locked(tmp_path, lock):
    from tests.test_trend import FakeEngine, _sleeves
    eng = FakeEngine(mode="live")
    tr = _sleeves(tmp_path, eng)
    x = tr.book("KR")
    x["valid"] = {"ok": True, "why": "통과", "at": 1}
    x["paper"]["started"] = "2025-12-26"
    asyncio.run(tr.tick())
    assert x["mode"] == "paper" and "실거래 잠금" in x["why"] and x["paper"]["rebal"] == "2026-01"     # 가상은 맞춤까지 함
    x["mode"] = "live"                                                          # 이미 실거래였고 보유 없음 → 가상, 쉬는 기간 없음
    asyncio.run(tr.tick())
    assert x["mode"] == "paper" and x["demoted_at"] is None and not eng.trades
    lock.on = False
    asyncio.run(tr.tick())
    assert x["mode"] == "live" and any(t[1] == "BUY" for t in eng.trades)


def test_trend_with_holdings_only_sells_while_locked(tmp_path, lock):
    from tests.test_trend import FakeEngine, _sleeves
    eng = FakeEngine(mode="live")
    eng.trading.hold = {"379800": 10, "102110": 1}              # 379800 은 평균 아래(팔 것), 102110 은 위(계속 보유)
    tr = _sleeves(tmp_path, eng)
    x = tr.book("KR")
    x.update(mode="live")
    x["live"].update(holds={"379800": 10, "102110": 1}, rebal="2025-12")
    x["valid"] = {"ok": True, "why": "통과", "at": 1}
    asyncio.run(tr.tick())
    assert eng.trades == [("379800", "SELL", 10)] and x["live"]["rebal"] == "2025-12"
    eng.trading.hold = {"102110": 1}
    asyncio.run(tr.tick())
    assert len(eng.trades) == 1 and x["mode"] == "live" and "팔기만" in x["why"]
    lock.on = False                                                             # 풀면 그달 살 것을 마저 산다
    asyncio.run(tr.tick())
    asyncio.run(tr.tick())
    assert any(t[1] == "BUY" for t in eng.trades)


def test_overnight_locked_buys_paper_only_and_still_sells(tmp_path, lock):
    from execution import overnight as O
    from tests.test_overnight import Eng, _sleeve
    e = Eng(datetime(2026, 12, 10, 15, 22), "CLOSING_AUCTION")
    s = _sleeve(tmp_path, e)
    s.st["valid"] = {"ok": True, "why": "통과", "rule": {}, "at": 1}
    s.st["mode"] = "live"
    asyncio.run(s.tick())
    assert e.trades == [] and s.st["paper"]["qty"] > 0 and s.st["mode"] == "paper" and s.st["demoted_at"] is None
    asyncio.run(s._buy_live(e, "2026-12-10", 80_000.0))                         # 바로 불러도
    assert e.trades == []
    s.st["live"].update(qty=5, entry=80_000.0, entry_day="2026-12-10")          # 잠그기 전에 산 것
    e.held = 5
    e._now = datetime(2026, 12, 11, 8, 46, tzinfo=e.tz)
    e.phase.value = "PREOPEN"
    asyncio.run(s.tick())
    assert e.trades == [("SELL", 5, 660)] and s.st["live"]["qty"] == 0
    assert O.SYM


# ------------------------------------------------------------------ 코인 현물
def _coin(tmp_path, monkeypatch):
    from coin import strategies as S
    from tests.test_crypto_lanes import _hub
    hub, now, h0 = _hub(tmp_path, monkeypatch, ready=True)
    hub.upbit_ok = True
    hub.tune = {"spot": {"BTC": {"use": "pos", "params": S.DEFAULTS[("spot", "BTC")][1],
                                 "families": {"pos": {"oos": [{"mdd": 0.1}, {"mdd": 0.08}]}}}}}
    hub.ratio_src["BTC"].hours[h0] = 0.1                        # 매수 신호
    hub.ratio_src["BTC"].last_snap = h0 + 3500
    monkeypatch.setattr("coin.lanes._now", lambda: h0 + 3600 + 60)
    return hub, hub.spot.st["coins"]["BTC"], h0


async def test_coin_spot_live_lane_trades_on_paper_while_locked(tmp_path, monkeypatch, lock):
    hub, cc, _ = _coin(tmp_path, monkeypatch)
    cc["mode"], cc["last_hour"] = "live", 0
    await hub.spot.step()
    assert hub.upbit.orders == [] and cc["mode"] == "paper" and cc["demoted_at"] == 0.0
    assert cc["pos"] and not cc["pos"]["live"]                  # 같은 신호를 가상으로는 산다
    ok, why = hub.spot.promote_check("BTC", 10 ** 10)
    assert not ok and "실거래 잠금" in why


async def test_coin_spot_buys_when_unlocked(tmp_path, monkeypatch, _unlocked):
    hub, cc, _ = _coin(tmp_path, monkeypatch)
    cc["mode"], cc["last_hour"] = "live", 0
    await hub.spot.step()
    assert hub.upbit.orders and hub.upbit.orders[0][0] == "buy"


async def test_coin_real_holding_is_sold_while_locked_and_survives_reset(tmp_path, monkeypatch, _unlocked):
    hub, cc, h0 = _coin(tmp_path, monkeypatch)
    cc["mode"], cc["last_hour"] = "live", 0
    await hub.spot.step()
    assert cc["pos"]["live"]
    _unlocked.on = True
    await hub.spot.step()
    assert cc["mode"] == "paper" and cc["pos"]["live"]
    hub.spot.reset_paper()                                      # 가상 기록 초기화가 실제 보유를 잊게 하지 않는다
    assert cc["pos"] and cc["pos"]["live"]
    monkeypatch.setattr("coin.lanes._now", lambda: h0 + 400 * 3600)
    await hub.spot.step()
    assert [o[0] for o in hub.upbit.orders] == ["buy", "sell"] and not (cc["pos"] or {}).get("live")


# ------------------------------------------------------------------ 켜고 끄기 (화면 → Runner)
def _runner(engines, tmp_path):
    from main import Runner
    r = Runner.__new__(Runner)
    r.engines, r.sent = engines, []

    async def tg(kind, msgs):
        r.sent += msgs
    r._tg_send = tg
    lk = LL.LiveLock(tmp_path / "live_lock.json")
    LL.set_instance(lk)
    return r, lk


async def test_switch_needs_confirm_word_and_leaves_day_trading_off(live, tmp_path):
    r, lk = _runner({"KR": live}, tmp_path)
    assert (await r.handle_live_lock({}))["on"] is True
    for bad in ({"on": False}, {"on": False, "confirm": "네"}, {"on": 0, "confirm": "해제"}, {"on": None}):
        assert not (await r.handle_live_lock(bad))["ok"] and lk.on
    assert not live.risk.manual_pause
    res = await r.handle_live_lock({"on": False, "confirm": "해제"})
    assert res["ok"] and res["on"] is False and not LL.LiveLock(lk.path).on
    assert live.risk.manual_pause                               # 푸는 순간 바로 사지 않는다
    await asyncio.sleep(0)
    assert any("풀었습니다" in t for t in r.sent)


async def test_locking_cancels_open_buys(live, tmp_path):
    r, lk = _runner({"KR": live}, tmp_path)
    lk.unlock()
    o = await live.om.submit_entry(EntrySignal("005930", 10_000.0, 9_800.0, "돌파", 1.0, 50.0), 1, 9_800.0)
    res = await r.handle_live_lock({"on": True})
    assert res["on"] and o.cancel_requested and "1건" in res["msg"] and LL.LiveLock(lk.path).on


async def test_http_api_requires_token_and_word(live, tmp_path, monkeypatch):
    from aiohttp.test_utils import TestClient, TestServer
    from ui.server import UIServer
    r, lk = _runner({"KR": live}, tmp_path)
    ui = UIServer({"KR": live}, "127.0.0.1", 0)
    ui.on_live_lock = r.handle_live_lock
    async with TestClient(TestServer(ui.app)) as cl:
        assert (await cl.post("/api/live_lock", json={"on": False, "confirm": "해제"})).status == 403
        q = {"t": ui.token}
        assert (await (await cl.get("/api/live_lock", params=q)).json())["on"] is True
        assert not (await (await cl.post("/api/live_lock", params=q, json={"on": False})).json())["ok"]
        assert not (await (await cl.post("/api/live_lock", params=q, data="x")).json())["ok"] and lk.on
        assert (await (await cl.post("/api/live_lock", params=q, json={"on": False, "confirm": "해제"})).json())["ok"]
        assert not lk.on
        assert (await (await cl.post("/api/live_lock", params=q, json={"on": True})).json())["on"] is True


def test_no_unguarded_order_request_in_the_code():
    """주문을 보내는 곳이 늘면 이 테스트가 알려 준다: 새 경로는 잠금을 거치게 만든 뒤 여기에 더한다."""
    import re
    from pathlib import Path
    root = Path(__file__).resolve().parent.parent
    hits = set()
    for p in root.rglob("*.py"):
        rel = p.relative_to(root).as_posix()
        if rel.startswith(("tests/", "research/", "build/")):
            continue
        if re.search(r"POST[^\n]*/(conditional-)?orders\"", p.read_text(encoding="utf-8")):
            hits.add(rel)
    assert hits == {"broker/toss_client.py", "coin/upbit.py"}


async def test_saver_tick_buys_while_locked_and_day_trade_paused(live, lock):
    """12-23: 잠금 때문에 단타가 정지 상태여도 장기 모으기 차례는 그대로 확인한다."""
    live.risk.manual_pause = True
    live.saver.due = lambda *a: True
    await live._saver_tick()
    v = json.dumps(live.saver.view(), ensure_ascii=False, default=str)
    assert "자동 매매가 꺼져" not in v and "실거래 잠금 중이라" not in v
