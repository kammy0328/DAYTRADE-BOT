"""12-09 디버깅: 페이퍼 가상 현금 섞임, 막힌 신호 알림, 실거래·페이퍼 체결 실시간 비교, 리플레이 로그, 주간 진단 입력."""
import logging


def test_shadow_paper_does_not_inherit_old_paper_mode_cash(settings, clock):
    from engine import Engine
    settings.mode = "paper"
    e = Engine(settings, clock=clock)                               # 예전 '페이퍼 모드' 엔진이 남긴 가상 현금
    d = e.day.isoformat()
    e.db.kv_set(f"{d}:paper", {"cash": 500_000.0, "holdings": {}, "conditionals": []})
    e.db.close()
    sh = Engine(settings, clock=clock, shadow=True)
    try:
        sh._restore_state()
        assert sh.paper.cash == sh.s.risk.capital and sh.paper.cash > 500_000     # 'sh:' 키라 섞이지 않음
        sh._persist_state()
        assert sh.db.kv_get(f"sh:{d}:paper")["cash"] == sh.paper.cash
        assert sh.db.kv_get(f"{d}:paper")["cash"] == 500_000.0
    finally:
        sh.db.close()


def test_missed_alert_caps(settings, clock):
    from engine import Engine
    settings.mode = "demo"
    settings.notify.missed_alerts = True          # 자세한 알림을 켠 경우 (기본은 꺼짐)
    e = Engine(settings, clock=clock)
    try:
        sent = []
        e.notifier.fire = lambda k, m, throttle_s=0: sent.append((k, m))
        e.mode, e.interactive = "live", True
        e.risk.manual_pause = False
        for i in range(10):
            e._missed_alert(f"S{i}", f"종목{i}", 1000, "RVOL 부족", {"rvol": 0.6})
        e._missed_alert("S0", "종목0", 1000, "RVOL 부족", {"rvol": 0.6})
        assert len(sent) == 6 and "0.6배" in sent[0][1] and "여기까지" in sent[-1][1]
        e.risk.manual_pause = True
        e._missed_st = None
        e._missed_alert("X", "x", 1, "RVOL 부족", None)
        assert len(sent) == 6                                           # 정지 중엔 안 보냄
    finally:
        e.db.close()


def test_fill_pair_alerts_when_live_much_worse():
    import main
    from types import SimpleNamespace
    alerts = []
    live = SimpleNamespace(om=SimpleNamespace(sec_type=lambda s: "STOCK"), scanner=SimpleNamespace(name=lambda s: "에이"),
                           _alert=lambda k, m: alerts.append((k, m)))
    r = main.Runner.__new__(main.Runner)
    r.engines = {"KR": live}
    r._fill_pair("KR", "paper", "A", "ENTRY", 10_000)
    r._fill_pair("KR", "live", "A", "ENTRY", 10_050)                  # 5틱 · 0.5% 불리
    assert alerts and alerts[0][0] == "FILL_GAP" and "5틱" in alerts[0][1]
    r._fill_pair("KR", "live", "B", "ENTRY", 10_010)
    r._fill_pair("KR", "paper", "B", "ENTRY", 10_000)                 # 1틱이면 알리지 않음
    assert len(alerts) == 1


def test_replay_thread_logs_are_filtered():
    import threading
    import main
    f = main._QuietReplay()
    rec = logging.LogRecord("orders", logging.INFO, "", 0, "x", None, None)
    rec.threadName = "replay-KR"
    assert not f.filter(rec)
    rec.levelno = logging.WARNING
    assert f.filter(rec)
    rec2 = logging.LogRecord("orders", logging.INFO, "", 0, "x", None, None)
    rec2.threadName = threading.current_thread().name
    assert f.filter(rec2)


def test_review_input_has_blocked_signals():
    from intel.review import build_input
    ex = {"missed": {"US": {"sum": {"rows": [{"block": "RVOL 부족", "n": 9, "target_first": 6, "stop_first": 2}]}}}}
    d = build_input("US", [], ex, [], "x", {}, [])
    assert d["blocked_signals_30d"][0]["n"] == 9


def test_cost_estimate_when_broker_reports_zero():
    from execution.order_manager import OrderManager
    d, est = OrderManager._est(0.0, 0.0, 144.0)
    assert (d, est) == (144.0, 144.0)                       # 0 으로 오면 요율로 추정
    d, est = OrderManager._est(150.0, est, 0.0)
    assert (d, est) == (6.0, 0.0)                           # 나중에 실제 값이 오면 추정분만큼 빼고 차이만
    assert OrderManager._est(30.0, 0.0, 99.0) == (30.0, 0.0)


def test_backfill_costs_once(settings, clock):
    from engine import Engine
    settings.mode = "demo"
    e = Engine(settings, clock=clock)
    try:
        e.interactive = True
        e.db._exec("""INSERT INTO trades(day, mode, symbol, name, entry_time, exit_time, qty, entry_price, exit_price, gross, costs, net, reason)
                      VALUES('2026-12-08','live','114800','KODEX 인버스','a','b',761,1261,1254,-5327,0,-5327,'TRAILING_STOP')""")
        e.db._exec("""INSERT INTO trades(day, mode, symbol, name, entry_time, exit_time, qty, entry_price, exit_price, gross, costs, net, reason)
                      VALUES('2026-12-08','live','005930','삼성전자','a','b',10,70000,71000,10000,0,10000,'TAKE_PROFIT')""")
        e.s.regime.inverse_symbols = ["114800"]
        e._backfill_costs()
        rows = {r["symbol"]: r for r in e.db._query("SELECT symbol, costs, net FROM trades")}
        r = e.s.risk
        inv = 761 * 1261 * r.commission_rate + 761 * 1254 * r.commission_rate          # ETF: 거래세 없음
        assert abs(rows["114800"]["costs"] - inv) < 1e-6 and abs(rows["114800"]["net"] - (-5327 - inv)) < 1e-6
        assert rows["005930"]["costs"] > 10 * 71000 * r.sell_tax_rate                    # 주식: 거래세 포함
        before = rows["005930"]["net"]
        e._backfill_costs()                                                              # 두 번째는 아무것도 안 함
        assert e.db._query("SELECT net FROM trades WHERE symbol='005930'")[0]["net"] == before
    finally:
        e.db.close()


def test_size_zero_reason(settings, clock):
    from execution.portfolio import Portfolio
    from execution.risk_manager import RiskManager
    r = RiskManager(settings, Portfolio(settings), clock)
    assert r.size(100_000, 99_000, 50_000) == 0 and "주문가능 현금" in r.last_size_why
    assert r.size(10_000, 9_900, 1e9) > 0 and r.last_size_why == ""


def test_capital_advice_suggests_max_when_cash_idle(settings, clock):
    from engine import Engine
    settings.mode = "demo"
    e = Engine(settings, clock=clock)
    try:
        e.mode, e.market = "live", "US"
        e.s.risk.capital, e.s.risk.capital_max = 827.21, False
        e.account = {"buying_power": 900.21}
        e.cap_plan, e.cap_target = None, None
        a = e.capital_advice()
        assert a and a["to"] == "max" and "최대" in a["title"]
        e.cap_target = 827.21                                      # 자금 계획이 지금 금액을 맞다고 하면 제안 안 함
        assert e.capital_advice() is None or e.capital_advice()["to"] != "max"
    finally:
        e.db.close()


async def test_db_maintenance_vacuums_on_sunday(tmp_path, monkeypatch, settings, clock):
    import sqlite3
    from datetime import datetime as real_dt
    import main
    from engine import Engine
    monkeypatch.setattr(main, "DATA_DIR", tmp_path)
    settings.mode = "demo"
    e = Engine(settings, clock=clock)
    try:
        cache = tmp_path / main.Path(e.s.db_path).name.replace(".sqlite3", "_cache.sqlite3")
        con = sqlite3.connect(cache)
        con.execute("CREATE TABLE t(x)")
        con.executemany("INSERT INTO t VALUES(?)", [("x" * 1000,) for _ in range(3000)])
        con.commit()
        con.execute("DELETE FROM t")
        con.commit()
        con.close()
        big = cache.stat().st_size
        e._is_busy = lambda: False
        r = main.Runner.__new__(main.Runner)
        r.engines = {"KR": e}

        class Sun(real_dt):
            @classmethod
            def now(cls, tz=None):
                return real_dt(2026, 12, 13, 12, 0, tzinfo=tz)           # 일요일
        import datetime as dtm
        monkeypatch.setattr(dtm, "datetime", Sun)
        await r._db_maintenance()
        assert cache.stat().st_size < big
    finally:
        e.db.close()


def test_today_card(settings, clock, tmp_path, monkeypatch):
    import main
    from engine import Engine
    monkeypatch.setattr(main, "DATA_DIR", tmp_path)
    settings.mode = "demo"
    e = Engine(settings, clock=clock)
    try:
        r = main.Runner.__new__(main.Runner)
        r.paper_engines, r.cand_engines = {}, {}
        c = r._today_card("KR", e)
        assert c["signals"] == 0 and c["live"]["n"] == 0 and c["paper"] is None
    finally:
        e.db.close()


def test_missed_alert_off_by_default(settings, clock):
    from engine import Engine
    from config.settings import NotifySettings
    assert NotifySettings().missed_alerts is False and NotifySettings().detail is False
    settings.mode = "demo"
    e = Engine(settings, clock=clock)
    try:
        sent = []
        e.notifier.fire = lambda k, m, throttle_s=0: sent.append((k, m))
        e.mode, e.interactive = "live", True
        e.risk.manual_pause = False
        e.s.notify.missed_alerts = False
        e._missed_alert("S0", "종목0", 1000, "RVOL 부족", {"rvol": 0.6})
        assert sent == []
    finally:
        e.db.close()


async def test_detail_only_kinds_are_quiet_by_default(settings):
    from notify.telegram import Notifier
    settings.secrets.telegram_bot_token, settings.secrets.telegram_chat_id = "1:x", "1"
    n = Notifier(settings, "live")
    n.enabled = False
    for k in ("MISSED", "COMPARE", "REPORT", "BRIEF", "WAKE"):
        assert await n.send(k, "x", 0) is False
    assert n.sent == []
    await n.send("KILL_SWITCH", "정지", 0)
    assert len(n.sent) == 1
    n.detail = True
    await n.send("REPORT", "마감", 0)
    assert len(n.sent) == 2


def test_paper_follows_live_strategy(settings, clock):
    """12-09: 실거래는 아침에 '거래량 2배부터'로 바뀌었는데 페이퍼는 기본(3배) 그대로라 같은 신호를 페이퍼만 막았다."""
    import copy as _c
    from engine import Engine
    settings.mode = "demo"
    live = Engine(settings, clock=clock)
    ps = _c.deepcopy(settings)
    paper = Engine(ps, clock=clock, shadow=True)
    try:
        paper.peer = live
        paper.s.risk.capital = 358_000
        live.s.wf_pick, live.s.scanner.min_rvol = "rvol2", 2.0
        paper._follow_peer()
        assert paper.s.wf_pick == "rvol2" and paper.s.scanner.min_rvol == 2.0
        assert paper.s.risk.capital == 358_000                      # 가상 운용 금액은 그대로
        live.s.scanner.min_rvol = 3.0                              # 깊은 복사: 실거래 값을 바꿔도 페이퍼는 안 따라 바뀜
        assert paper.s.scanner.min_rvol == 2.0
    finally:
        live.db.close()
        paper.db.close()


async def test_regime_lock_holds_minimum_time(settings, clock):
    """시장 필터 3분 유지 후보: -1.5% 근처에서 잠김·해제가 1분마다 바뀌지 않게."""
    from market_data.regime_filter import RegimeFilter
    class MD:
        async def get_index_prices(self, syms):
            return {}
    rf = RegimeFilter(settings, md=MD(), candles=None, clock=clock)
    rf.r.min_lock_s = 180
    reasons = iter(["KOSPI -1.55% 급락", "", "", "", ""])
    rf.evaluate = lambda: next(reasons)
    rf.indices = {}

    async def step(sec):
        clock.advance(sec)
        await rf.update()
        return rf.lock_reason
    assert "급락" in await step(1)
    assert "급락" in await step(60)          # 1분 뒤 풀릴 조건이어도 유지
    assert "급락" in await step(60)
    assert await step(70) == ""              # 3분 넘으면 풀림
    rf.r.min_lock_s = 0


async def test_server_stop_cancelled_after_exit_and_resized_after_partial(settings, clock, monkeypatch):
    """실거래 안전: 팔고 나면 서버측 비상 손절을 지운다 (남아 있으면 나중에 같은 종목을 사용자가 들고 있을 때 팔 수 있음)."""
    import asyncio
    from core.models import Position
    from engine import Engine
    settings.mode = "demo"
    e = Engine(settings, clock=clock)
    try:
        calls = []

        class T:
            async def place_stop_conditional(self, cid, sym, qty, trig, exp):
                calls.append(("place", sym, qty, trig))
                return f"C{len(calls)}"

            async def cancel_conditional(self, cid):
                calls.append(("cancel", cid))
        e.trading = T()
        e.s.risk.catastrophe_stop = True
        monkeypatch.setattr(asyncio, "sleep", _nosleep)
        e.pf.positions["042000"] = Position("042000", "카페24", 50, 23400.0, clock.now())
        await e._sync_catastrophe("042000")
        assert calls[0][:3] == ("place", "042000", 50) and calls[0][3] < 23400 * 0.97
        e.pf.positions["042000"].qty = 20                            # 분할 매도 → 수량 맞춰 다시 등록
        await e._sync_catastrophe("042000")
        assert calls[1] == ("cancel", "C1") and calls[2][:3] == ("place", "042000", 20)
        del e.pf.positions["042000"]                                  # 전량 매도
        await e._sync_catastrophe("042000")
        assert calls[3] == ("cancel", "C3") and "042000" not in e._cat_ids
    finally:
        e.db.close()


_real_sleep = __import__("asyncio").sleep


async def _nosleep(*a, **k):
    await _real_sleep(0)


def test_auto_capital_keeps_cash(settings, clock):
    """자동 운용 금액은 계좌의 10% 를 현금으로 남긴다 (장기 모으기·수수료·출금 완충). 직접 정한 금액엔 적용 안 함."""
    from core.models import Position
    from engine import Engine
    settings.mode = "demo"
    e = Engine(settings, clock=clock)
    try:
        e.mode = "live"
        e.cash_reserve = lambda: 0.0
        e.s.risk.capital_max, e.s.risk.cash_keep_pct = True, 0.10
        assert abs(e._avail_capital(1_000_000) - 900_000) < 1e-6
        e.pf.positions["A"] = Position("A", "가", 10, 10_000.0, clock.now())       # 보유 10만원 포함 계좌 110만원
        assert abs(e._avail_capital(1_000_000) - (1_100_000 * 0.9)) < 1e-6
        e.s.risk.capital_max = False
        assert abs(e._avail_capital(1_000_000) - 1_100_000) < 1e-6
        assert "현금 10% 남김" in (setattr(e.s.risk, "capital_max", True) or e._capital_auto())
    finally:
        e.db.close()


def test_chart_payload_has_tick(settings, clock):
    """차트 현재가 옆 '1틱' 표시: 국내 23,400원 → 50원, ETF 1,259원 → 1원 (호가 단위)."""
    from engine import Engine
    settings.mode = "demo"
    e = Engine(settings, clock=clock)
    try:
        e.candles.chart_payload = lambda s: {"symbol": s, "bars": [{"c": 23400.0}], "vwap": None}
        e.db.fills_for_symbol = lambda d, s: []
        e.db.trades_for_day = lambda d: []
        p = e.chart("042000")
        assert p["tick"] == 50 and p["tick_text"] == "50원"
        e.candles.chart_payload = lambda s: {"symbol": s, "bars": [{"c": 1259.0}], "vwap": None}
        e.scanner.security_type = lambda s: "ETF"
        assert e.chart("114800")["tick"] == 1
    finally:
        e.db.close()


async def test_inverse_waits_for_pullback_to_vwap(settings, clock):
    """후보 '인버스는 VWAP 근처로 눌릴 때만': 12-09 처럼 VWAP 1,255 보다 0.4% 위(1,260)면 사지 않고 기다린다."""
    from datetime import timedelta
    from types import SimpleNamespace
    from core.clock import Phase
    from engine import Engine
    settings.mode = "demo"
    e = Engine(settings, clock=clock)
    try:
        r = e.s.regime
        r.inverse_symbols, r.inverse_mode, r.inverse_wait_min = ["114800"], "hold", 15
        r.inverse_cooldown_min, r.inverse_min_drop, r.inverse_max_vwap_ext = 0, 0.0, 0.001
        e.regime.lock_reason = "KOSPI 5분봉 20이평 5봉 하회"
        e._lock_since = clock.now() - timedelta(minutes=20)
        e.phase = Phase.TRADING
        e._past_entry_window = lambda: False
        e.risk.manual_pause = False
        e.candles.series["114800"] = SimpleNamespace(vwap=1255.0, seeded=True, atr=lambda n=14: 2.0)
        px = {"v": 1260.0}
        e.last_price = lambda s: px["v"]
        tried = []

        async def fake_try(sig):
            tried.append(sig.price)
        e._try_entry = fake_try
        await e._inverse_hold_tick()
        assert tried == []                                  # VWAP +0.4% → 기다림
        px["v"] = 1256.0
        await e._inverse_hold_tick()
        assert tried == [1256.0]                            # +0.08% → 삼
        r.inverse_max_vwap_ext, e._inv_try_at, px["v"] = 0.0, None, 1260.0
        await e._inverse_hold_tick()
        assert tried == [1256.0, 1260.0]                    # 지금 기본(0 = 안 봄)은 그대로 산다
    finally:
        e.db.close()


def test_inverse_time_cut_and_weight(settings, clock):
    from datetime import timedelta
    from core.models import ExitReason, Position
    from engine import Engine
    settings.mode = "demo"
    e = Engine(settings, clock=clock)
    try:
        g = e.s.regime
        g.inverse_symbols, g.inverse_max_hold_min, g.inverse_flat_band = ["114800"], 60, 0.003
        p = Position("114800", "KODEX 인버스", 1893, 1260.0, clock.now() - timedelta(minutes=61))
        e.risk.hold_symbols = {"114800"}
        sig = e.risk.evaluate(p, 1261.0, clock.now(), "ETF", 2.0)
        assert sig is not None and sig.reason == ExitReason.TIME_CUT                  # 1시간 +0.08% → 정리
        p2 = Position("114800", "KODEX 인버스", 1893, 1260.0, clock.now() - timedelta(minutes=30))
        assert e.risk.evaluate(p2, 1261.0, clock.now(), "ETF", 2.0) is None            # 30분은 아직
        p3 = Position("114800", "KODEX 인버스", 1893, 1260.0, clock.now() - timedelta(minutes=90))
        assert e.risk.evaluate(p3, 1270.0, clock.now(), "ETF", 2.0) is None            # +0.8% 로 움직이면 보유
        e.risk.r.capital = 10_000_000
        base = e.risk.size(1260.0, 1259.0, 50_000_000)            # 비중이 정하는 수량 (기본 40%)
        half = e.risk.size(1260.0, 1259.0, 50_000_000, weight=0.2)
        assert base > 0 and abs(half - base / 2) <= 1
    finally:
        e.db.close()
