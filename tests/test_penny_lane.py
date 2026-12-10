"""동전주 탭: 가격대 설정·후보·자동 판단(검증형)·실거래 승급 조건·같은 계좌 종목 나눔(표시·알림·잔고 대조)."""
import json
from types import SimpleNamespace

import pytest

from broker.toss_client import TossClient
from execution.claims import MAIN, Claims, set_instance


@pytest.fixture
def data_dir(tmp_path, monkeypatch):
    import backtest.auto_tune as at, backtest.walkforward as wf, config.settings as cs
    for mod in (at, wf, cs):
        monkeypatch.setattr(mod, "DATA_DIR", tmp_path)
    return tmp_path


@pytest.fixture
def board():
    c = Claims(None)
    set_instance(c)
    yield c
    set_instance(None)


def test_load_settings_penny_band_and_files(data_dir, monkeypatch):
    from config.settings import load_settings
    monkeypatch.setenv("SCANNER_MIN_PRICE", "5000")             # 메인 단타용 환경변수가 동전주 가격대를 깨면 안 됨
    s = load_settings("paper", market="KR", lane="penny")
    assert s.lane == "penny" and s.fkey == "kr_penny" and s.db_path.endswith("daytrade_kr_penny.sqlite3")
    assert (s.scanner.min_price, s.scanner.max_price) == (300, 999)
    assert "MARKET_TRADING_VOLUME" in s.scanner.ranking_kinds and s.regime.inverse_symbols == []
    u = load_settings("paper", market="US", lane="penny")
    assert u.fkey == "us_penny" and u.scanner.max_price == 2.99 and u.scanner.min_price == 0.5
    main = load_settings("paper", market="KR")
    assert main.fkey == "kr" and main.scanner.max_price == 0 and main.lane == ""


def test_penny_active_params_file_is_separate(data_dir):
    from datetime import datetime
    from config.settings import load_settings
    (data_dir / "active_params_kr_penny.json").write_text(json.dumps(
        {"generated_at": datetime.now().isoformat(), "pick": "pn_wide", "params": {"risk.stop_loss_pct": 0.035}}), encoding="utf-8")
    s = load_settings("paper", market="KR", lane="penny")
    assert s.wf_pick == "pn_wide" and s.risk.stop_loss_pct == 0.035
    assert s.scanner.max_price == 999                          # 탭 기본값은 그대로
    assert load_settings("paper", market="KR").wf_pick != "pn_wide"


def test_scanner_max_price_reject():
    from config.settings import ScannerSettings
    from market_data.scanner import static_reject
    from broker.base_client import StockInfo
    sc = ScannerSettings(min_price=300, max_price=999, min_trading_amount=0)
    info = StockInfo("000001", "가", "KOSDAQ", "STOCK", True)
    assert static_reject(info, 1200, 1e10, sc) == "가격대 밖"
    assert static_reject(info, 200, 1e10, sc) == "저가주"
    assert static_reject(info, 500, 1e10, sc) == ""


def test_candidates_and_make_settings_lane():
    from backtest.walkforward import candidates, make_settings
    c = candidates("KR", "penny")
    assert "pn_base" in c and "mom_base" not in c and "pn_staged" in c
    assert "pn_classic" in candidates("US", "penny")
    s = make_settings("KR", c["pn_hiband"], lane="penny")
    assert s.lane == "penny" and s.scanner.min_price == 500 and s.scanner.max_price == 999
    assert make_settings("KR", {}).scanner.max_price == 0


def _mat(keys, rows):
    return {k: dict(zip(keys, v)) for k, v in rows.items()}


def test_decide_lane_proven_and_paper_only(data_dir):
    from backtest.auto_tune import AutoTuner
    from config.settings import load_settings
    t = AutoTuner(load_settings("paper", market="KR", lane="penny"))
    assert t.path.name == "wf_matrix_kr_penny.json" and t.calib_path.name == "exec_calib_kr_penny.json"
    keys = [f"2026-11-{d:02d}" for d in range(1, 23)]
    good = [0.004 if i % 3 else -0.001 for i in range(22)]
    bad = [-0.002] * 22
    res = t.decide_lane(_mat(keys, {"pn_base": bad, "pn_wide": good}))
    assert res["pick"] == "pn_wide" and res["proven"]
    body = json.loads((data_dir / "active_params_kr_penny.json").read_text(encoding="utf-8"))
    assert body["proven"] is True and body["params"]["risk.stop_loss_pct"] == 0.035
    res = t.decide_lane(_mat(keys, {"pn_base": bad, "pn_tight": [-0.001] * 22}))
    assert res["pick"] == "pn_tight" and not res["proven"] and res["trade"]     # 가상 매매는 계속 (기록 쌓기)
    assert json.loads((data_dir / "active_params_kr_penny.json").read_text(encoding="utf-8"))["proven"] is False
    res = t.decide_lane(_mat(keys[:3], {"pn_wide": good[:3]}))
    assert res["pick"] == "pn_base" and not res["proven"]                        # 3일뿐 → 기본 후보


async def test_replay_volume_ranking():
    from datetime import date, datetime
    from backtest.market_replay import ReplayDataset, ReplayMarket
    from core.clock import KST, SimClock
    d = date(2026, 12, 7)
    t0 = datetime(2026, 12, 7, 9, 0, tzinfo=KST)
    bars = {"A": [{"t": t0, "o": 500, "h": 500, "l": 500, "c": 500, "v": 1_000_000}],     # 거래대금 5억 · 100만주
            "B": [{"t": t0, "o": 50_000, "h": 50_000, "l": 50_000, "c": 50_000, "v": 20_000}]}   # 10억 · 2만주
    ds = ReplayDataset(bars, {("A", d): 480, ("B", d): 49_000}, {"A": "A", "B": "B"}, {d: ["A", "B"]})
    clk = SimClock(datetime(2026, 12, 7, 9, 5, tzinfo=KST), manual=True)
    rm = ReplayMarket(ds, clk)
    rm.day = d
    vol = await rm.get_rankings("MARKET_TRADING_VOLUME")
    amt = await rm.get_rankings("MARKET_TRADING_AMOUNT")
    assert [r.symbol for r in vol] == ["A", "B"] and [r.symbol for r in amt] == ["B", "A"]
    assert vol[0].volume == 1_000_000


def test_claims_board(tmp_path):
    c = Claims(tmp_path / "claims.json")
    assert c.claim("penny:KR", "KR", "000100") and not c.claim(MAIN, "KR", "000100")
    assert c.others(MAIN, "KR") == {"000100"} and c.mine("penny:KR", "KR") == {"000100"}
    c2 = Claims(tmp_path / "claims.json")                              # 다시 켜도 주인을 안다
    assert c2.owner("KR", "000100") == "penny:KR"
    c.set("penny:KR", "KR", {"000200"})
    assert c.mine("penny:KR", "KR") == {"000200"}
    c.release("penny:KR", "KR", "000200")
    assert c.others(MAIN, "KR") == set()


def test_order_updates_route_to_claim_owner(settings, board):
    c = TossClient(settings, trading_enabled=True)
    main, lane = [], []
    c.register("KR", on_order_update=lambda u: main.append(u.symbol))
    c.add_owner("penny:KR", on_order_update=lambda u: lane.append(u.symbol))
    board.claim("penny:KR", "KR", "000300")

    def frame(sym):
        return {"type": "message", "topic": "personal:order:x",
                "data": {"order": {"orderId": "o1", "symbol": sym, "side": "BUY", "status": "FILLED"}, "event": "FILLED"}}
    c.handle_frame(frame("000300"))
    c.handle_frame(frame("005930"))
    assert lane == ["000300"] and main == ["005930"]
    c.remove_owner("penny:KR")
    c.handle_frame(frame("000300"))
    assert main == ["005930", "000300"]                                  # 주인 엔진이 없으면 예전처럼 메인으로


class _Broker:
    def __init__(self, holds):
        self.holds = holds

    async def get_holdings(self, market="KR"):
        from broker.base_client import Holding
        return [Holding(s, s, q, 500.0, 500.0) for s, q in self.holds.items()]

    async def get_open_orders(self):
        return []


async def test_reconciler_skip_and_adopt_only(settings, clock):
    from execution.portfolio import Portfolio
    from execution.reconciler import Reconciler
    from execution.risk_manager import RiskManager
    settings.execution.mismatch_safe_mode = False
    br = _Broker({"000300": 10, "005930": 3})
    pf = Portfolio(settings)
    om = SimpleNamespace(active_orders=lambda: [])
    rec = Reconciler(settings, br, pf, om, RiskManager(settings, pf, clock), clock, None, None, name_of=lambda s: s)
    rec.skip = lambda: {"000300"}                         # 메인: 동전주 탭 표시 종목은 가져오지 않는다
    await rec.run()
    assert set(pf.positions) == {"005930"}
    pf2 = Portfolio(settings)
    rec2 = Reconciler(settings, br, pf2, om, RiskManager(settings, pf2, clock), clock, None, None, name_of=lambda s: s)
    rec2.adopt_only = lambda: {"000300"}                 # 동전주 실거래: 자기 표시 종목만
    await rec2.run()
    assert set(pf2.positions) == {"000300"}


def test_promote_and_demote_rules():
    from execution.penny_lane import promote_check, demote_check
    ok, why = promote_check(True, True, None, "2026-11-21")
    assert ok, why                                                                     # 검증 통과면 가상 기간 없이 바로
    assert not promote_check(True, False, None, "2026-11-21")[0]                      # 메인이 실거래 아님
    assert not promote_check(False, True, None, "2026-11-21")[0]                      # 리플레이 검증 실패
    assert not promote_check(True, True, "2026-11-15", "2026-11-21")[0]               # 내려온 지 6일
    assert promote_check(True, True, "2026-11-01", "2026-11-21")[0]
    live = {"2026-11-22": 10_000.0, "2026-11-23": -50_000.0}
    assert demote_check(live, "2026-11-22", 500_000, 0, True)[0]                           # 고점 대비 10% 하락
    assert not demote_check({"2026-11-22": 1000.0}, "2026-11-22", 500_000, 0, True)[0]
    assert demote_check({}, "2026-11-22", 500_000, 2, True)[0]
    assert demote_check({}, "2026-11-22", 500_000, 0, False)[0]


async def test_penny_engines_paper_tuner_and_live_isolation(settings, data_dir, board, monkeypatch):
    from config.settings import load_settings
    from engine import Engine
    shared = TossClient(settings, trading_enabled=True)
    main = Engine(settings, md=shared, trading=shared)
    s = load_settings("paper", market="KR", lane="penny")
    s.db_path = str(data_dir / "p.sqlite3")
    pe = Engine(s, md=shared, shadow=True, variant="penny")
    try:
        assert pe.mode == "paper" and pe.tuner is not None and pe.tuner.lane == "penny"
        assert "penny:KR" in shared._followers and not pe.lane_live and pe.claim_owner == MAIN
        assert pe.auto_label().startswith("동전주")
    finally:
        await pe.stop()
        pe.db.close()
    s2 = load_settings("live", market="KR", lane="penny")
    s2.db_path = str(data_dir / "p2.sqlite3")
    le = Engine(s2, md=shared, trading=shared, shadow=True, variant="penny", lane_live=True)
    le.peer = main
    main.mode = "live"
    try:
        assert le.mode == "live" and le.lane_live and le.paper is None and le.om.estimate_costs
        assert "penny:KR" in shared._owners and le.rec.adopt_only is not None
        assert le._lane_block("000300") == "" and board.owner("KR", "000300") == "penny:KR"
        assert main._lane_block("000300") == "동전주 탭이 거래 중인 종목"
        from core.models import Position
        from datetime import datetime
        main.pf.positions["000400"] = Position("000400", "x", 1, 900.0, datetime.now())
        assert le._lane_block("000400") == "메인 단타가 거래 중인 종목"
        le._claim_grace.clear()
        le._claim_sync()                                   # 보유·주문이 없으면 표시를 푼다
        assert board.others(MAIN, "KR") == set()
        main.cash_reserve = lambda: 300_000.0
        assert main._avail_capital(1_000_000.0) == pytest.approx(700_000.0 + 900.0)
    finally:
        await le.stop()
        le.db.close()
        main.db.close()
    assert "penny:KR" not in shared._owners


async def test_penny_lanes_manager_promotes_when_rules_pass(settings, data_dir, board, monkeypatch):
    from execution import penny_lane as PL
    started = []

    class FE:
        def __init__(self, live):
            self.lane_live = live
            self.pf = SimpleNamespace(positions={})
            self.om = SimpleNamespace(active_orders=lambda: [])
            self.s = SimpleNamespace(risk=SimpleNamespace(capital=500_000.0), db_path=str(data_dir / "x.sqlite3"))
            self.phase = SimpleNamespace(value="AFTER")
            self.mode = "live" if live else "paper"
            self._tune_task = None
            import zoneinfo
            self.tz = zoneinfo.ZoneInfo("Asia/Seoul")
            from datetime import datetime
            self.clock = SimpleNamespace(now=lambda: datetime(2026, 12, 8, 16, 0, tzinfo=self.tz))
            kv = {}
            self.db = SimpleNamespace(kv_get=lambda k, d=None: kv.get(k, d), kv_set=lambda k, v: kv.__setitem__(k, v),
                                      daily_summary=lambda n: [{"day": f"2026-11-{d:02d}", "net": 2000.0} for d in range(1, 21)])

        def _is_market_hours(self):
            return False

        async def stop(self):
            pass

    async def fake_start(self, m, live=False):
        e = FE(live)
        self.engines[m] = e
        started.append(live)
        return e

    async def fake_stop(self, m):
        self.engines.pop(m, None)
    monkeypatch.setattr(PL.PennyLanes, "start", fake_start)
    monkeypatch.setattr(PL.PennyLanes, "stop", fake_stop)
    runner = SimpleNamespace(_shared=SimpleNamespace(trading_enabled=True), engines={"KR": SimpleNamespace(mode="live")},
                             assets=SimpleNamespace(now_view={"total": 10_000_000}))
    lanes = PL.PennyLanes(runner, data_dir)
    await lanes.ensure()
    assert started == [False]                                             # 검증 전엔 가상 매매
    await lanes.ensure()
    assert started == [False] and "검증" in lanes.lane("KR")["why"]
    (data_dir / "active_params_kr_penny.json").write_text(json.dumps({"proven": True}), encoding="utf-8")
    await lanes.ensure()                                                  # 리플레이 검증 통과 → 기록 기간 없이 바로
    assert lanes.lane("KR")["mode"] == "live" and started == [False, True], lanes.lane("KR")["why"]
    assert lanes.view("KR")["mode"] == "live"
    assert json.loads((data_dir / "lane_penny.json").read_text(encoding="utf-8"))["KR"]["mode"] == "live"
    runner._shared.trading_enabled = False                                # 메인이 가상으로 바뀌면 다음 점검에서 내린다
    lanes.lane("KR")["checked"] = ""
    await lanes.ensure()
    assert lanes.lane("KR")["mode"] == "paper" and started[-1] is False


async def test_dataset_band_and_daily_reuse(tmp_path, monkeypatch):
    from datetime import datetime, timedelta
    import config.settings as cs
    from backtest import toss_dataset as TD
    from config.settings import load_settings
    from core.clock import KST
    monkeypatch.setattr(cs, "DATA_DIR", tmp_path)
    TD._DAILY.clear()
    calls = {"daily": 0}
    today = datetime.now(KST).date()
    days = [today - timedelta(days=i) for i in range(6, 0, -1)]

    class Cli:
        async def _request(self, method, path, group, params=None):
            if path.endswith("/stocks/all"):
                return [{"symbol": "000100", "name": "가"}, {"symbol": "000200", "name": "나"}] if params["market"] == "KOSPI" else []
            return {"candles": []}

        async def get_daily_candles(self, s, n):
            calls["daily"] += 1
            px = {"000100": 500.0, "000200": 50_000.0}.get(s, 10_000.0)
            return [{"t": datetime.combine(d, datetime.min.time(), tzinfo=KST), "o": px, "h": px, "l": px, "c": px,
                     "v": 10_000_000 / px} for d in days]

        async def get_candles_1m(self, s, n, before=None):
            return []
    s = load_settings("paper", market="KR", lane="penny")
    ds = await TD.build_from_toss(s, "KR", 3, top_n=10, progress=lambda *_: None, cli=Cli(), band=(300, 999))
    assert all(u == ["000100"] for u in ds.universe.values())            # 5만원 종목은 동전주 유니버스에 없음
    first = calls["daily"]
    main = load_settings("paper", market="KR")
    ds2 = await TD.build_from_toss(main, "KR", 3, top_n=10, progress=lambda *_: None, cli=Cli())
    extra = (set(main.regime.inverse_symbols) | set(main.regime.bull_symbols) | set(TD.INDEX_PROXY.values())
             | TD.KR_INVERSE_EXTRA)
    assert calls["daily"] - first == len(extra)                            # 전 종목 일봉은 다시 받지 않음 (지수 대용·인버스만)
    assert all(set(u) == {"000100", "000200"} for u in ds2.universe.values())
    assert (tmp_path / "daytrade_cache.sqlite3").exists()                  # 동전주도 메인 분봉 캐시를 같이 씀
    TD._DAILY.clear()


async def test_reload_profile_keeps_shadow_capital(settings, data_dir):
    from config.settings import load_settings
    from engine import Engine
    shared = TossClient(settings, trading_enabled=False)
    s = load_settings("paper", market="KR", lane="penny")
    s.db_path = str(data_dir / "p3.sqlite3")
    e = Engine(s, md=shared, shadow=True, variant="penny")
    try:
        e._set_shadow_capital(500_000)
        e.s.risk.commission_rate = 0.0001
        e.reload_profile()                                     # 자동 판단 적용 뒤에도 가상 운용 금액·실제 수수료율 유지
        assert e.s.risk.capital == 500_000 and e.s.risk.commission_rate == 0.0001
        assert e.s.scanner.max_price == 999
    finally:
        await e.stop()
        e.db.close()


async def test_us_ranking_amount_is_usd(settings):
    """토스 순위의 미국 거래대금(원화)을 가격×거래량(달러)으로 바꿔 리플레이·설정 기준과 맞춘다."""
    c = TossClient(settings, trading_enabled=False)

    async def fake(method, path, group, params=None, **kw):
        return {"rankings": [{"rank": 1, "symbol": "TROO", "tradingVolume": 1_530_000, "tradingAmount": 3_720_313_210,
                              "price": {"lastPrice": 1.66, "basePrice": 1.25, "changeRate": 0.328}}]}
    c._request = fake
    us = await c.get_rankings("TOP_GAINERS", 100, True, market="US")
    assert abs(us[0].amount - 1.66 * 1_530_000) < 1e-6
    kr = await c.get_rankings("TOP_GAINERS", 100, True, market="KR")
    assert kr[0].amount == 3_720_313_210                       # 국내는 그대로 (원화)


def test_decide_lane_skips_leading_days_without_data(data_dir):
    """앞쪽 날들에 분봉이 없어 모든 후보가 0 이면 그 날들은 세지 않는다 (12-09: 32일 중 2일만 자료)."""
    from backtest.auto_tune import AutoTuner
    from config.settings import load_settings
    t = AutoTuner(load_settings("paper", market="KR", lane="penny"))
    keys = [f"2026-11-{d:02d}" for d in range(1, 31)]
    vals = [0.0] * 28 + [0.004, 0.003]
    res = t.decide_lane(_mat(keys, {"pn_base": vals, "pn_wide": [0.0] * 28 + [0.001, 0.0]}))
    assert res["days"] == 2 and not res["proven"] and "2/20" in res["why"]


async def test_tuners_take_turns_and_release_on_error(data_dir):
    """12-09: 국내·미국·동전주 자동 판단 4개가 같이 돌아 PC 가 1분 멈춤 → 시세 묶음·리플레이는 하나씩."""
    import asyncio
    from backtest import auto_tune as A
    from config.settings import load_settings
    a = A.AutoTuner(load_settings("paper", market="KR", lane="penny"))
    b = A.AutoTuner(load_settings("paper", market="US", lane="penny"))
    order = []

    async def slow(n, who=None):
        order.append(("start", who))
        await asyncio.sleep(0.05)
        order.append(("end", who))
        raise RuntimeError("시세 실패")
    a._dataset = lambda n, **kw: slow(n, "a")
    b._dataset = lambda n, **kw: slow(n, "b")
    r = await asyncio.gather(a.run(), b.run(), return_exceptions=True)
    assert all(isinstance(x, RuntimeError) for x in r)
    assert [x[0] for x in order] == ["start", "end", "start", "end"]       # 겹치지 않음
    assert not A.heavy_lock().locked()                                      # 실패해도 풀림
