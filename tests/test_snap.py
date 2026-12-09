"""감시 종목 수급·호가 기록, 시장 필터 로그 도배 방지, 기록 분석."""
import asyncio
import json
from datetime import datetime, timedelta
from types import SimpleNamespace

import engine as eng_mod
from core.clock import KST, Phase
from tools.daily_review import snap_outcomes


class Journal:
    def __init__(self):
        self.rows = []

    def write(self, now, kind, **d):
        self.rows.append({"k": kind, **d})


class Clock:
    def __init__(self):
        self.m = 1000.0

    def monotonic(self):
        return self.m

    def now(self):
        return datetime(2026, 12, 8, 11, 0, tzinfo=KST)


def fake_engine(market="KR", flow=True):
    e = eng_mod.Engine.__new__(eng_mod.Engine)
    e.market, e.phase, e._flow_at, e._stopping = market, Phase.TRADING, 0.0, False
    e.clock, e.journal = Clock(), Journal()
    w = lambda s, blocked="": SimpleNamespace(symbol=s, change=0.05, rvol=3.2, blocked=blocked)  # noqa: E731
    e.scanner = SimpleNamespace(watch={"A": w("A"), "B": w("B", "RVOL 부족")})
    e.pf = SimpleNamespace(positions={})
    e.candles = SimpleNamespace(series={})
    e.last_price = lambda s: 1000.0
    calls = []

    async def book(sym):
        calls.append(sym)
        return {"ask": 1001.0, "bid": 999.0, "ask_vol": 100, "bid_vol": 300}

    async def flow_get(sym, age):
        return {"foreigner": 10, "institution": 5, "program": 1, "fi_ratio": 0.08, "prog_ratio": 0.01}
    e.md = SimpleNamespace(get_orderbook=book)
    e._flow_ok = lambda: flow
    e._flow_get = flow_get
    return e, calls


def test_records_flow_and_book_for_whole_watch_list_every_two_minutes():
    e, calls = fake_engine()
    asyncio.run(e._flow_refresh())
    snaps = [r for r in e.journal.rows if r["k"] == "snap"]
    assert [r["s"] for r in snaps] == ["A", "B"]                 # 차단된 종목도 기록 (나중에 필터 검증용)
    a = snaps[0]
    assert a["fi_ratio"] == 0.08 and a["spread_bp"] == 20.0 and a["imb"] == 0.5 and a["px"] == 1000.0
    asyncio.run(e._flow_refresh())                               # 2분 안에는 다시 조회하지 않음
    assert calls == ["A", "B"]
    e.clock.m += eng_mod.SNAP_EVERY_S
    asyncio.run(e._flow_refresh())
    assert calls == ["A", "B", "A", "B"]


def test_us_records_book_only_and_skips_outside_trading():
    e, _ = fake_engine("US", flow=False)
    asyncio.run(e._flow_refresh())
    snap = [r for r in e.journal.rows if r["k"] == "snap"][0]
    assert "fi_ratio" not in snap and snap["spread_bp"] == 20.0
    e2, calls = fake_engine()
    e2.phase = Phase.CLOSED
    asyncio.run(e2._flow_refresh())
    assert calls == [] and e2.journal.rows == []


def test_regime_reason_kind_ignores_numbers():
    k = eng_mod._reason_kind
    assert k("QQQ -1.65% 급락") == k("QQQ -1.80% 급락") == "QQQ 급락"
    assert k("SPY 5분봉 20이평 8봉 하회") == k("SPY 5분봉 20이평 21봉 하회") != k("QQQ -1.6% 급락")
    assert k("") == ""


def test_snap_outcomes_groups_forward_returns(tmp_path):
    (tmp_path / "journal").mkdir()
    t0 = datetime(2026, 12, 8, 10, 0, tzinfo=KST)
    rows = [{"t": t0.isoformat(), "k": "snap", "s": "A", "px": 1000.0, "fi_ratio": 0.1, "spread_bp": 5, "imb": 0.5},
            {"t": t0.isoformat(), "k": "snap", "s": "B", "px": 1000.0, "fi_ratio": -0.1, "spread_bp": 40, "imb": -0.5}]
    for s, c in (("A", 1010.0), ("B", 990.0)):
        rows.append({"t": (t0 + timedelta(minutes=31)).isoformat(), "k": "bar", "s": s,
                     "ts": (t0 + timedelta(minutes=30)).isoformat(), "c": c})
    (tmp_path / "journal" / "kr_live_2026-12-08.jsonl").write_text("\n".join(json.dumps(r) for r in rows))
    out, lines = {}, []
    snap_outcomes(tmp_path, out, lines.append)
    g = out["snaps"]["groups"]
    assert out["snaps"]["n"] == 2
    assert g["수급(외인+기관 / 거래량)"]["순매수 5%↑"] == [1, 100.0, 1.0]
    assert g["호가 차이"]["30bp 초과"] == [1, -100.0, 0.0]


def test_background_job_failures_surface_after_three():
    e, _ = fake_engine()
    logs = []
    e.log = lambda lvl, msg, *a: logs.append((lvl, msg))

    async def boom():
        raise RuntimeError("x")

    async def fine():
        return None
    for _ in range(2):
        asyncio.run(e._guard_async("장기 모으기", boom))
    assert logs == []
    asyncio.run(e._guard_async("장기 모으기", boom))
    asyncio.run(e._guard_async("장기 모으기", boom))
    assert len(logs) == 1 and logs[0][0] == "warn" and "장기 모으기" in logs[0][1]   # 세 번째에 한 번만
    asyncio.run(e._guard_async("장기 모으기", fine))
    assert logs[-1] == ("info", "장기 모으기 다시 정상")


def test_replay_engines_never_notify_or_log_fills(tmp_path, caplog):
    import logging
    from backtest.walkforward import make_settings
    from backtest.market_replay import ReplayMarket
    s = make_settings("KR", {})
    s.db_path = str(tmp_path / "r.sqlite3")
    s.secrets.telegram_bot_token, s.secrets.telegram_chat_id, s.notify.telegram_enabled = "1:abc", "9", True
    md = ReplayMarket.__new__(ReplayMarket)
    from core.clock import SimClock
    e = eng_mod.Engine(s, md=md, trading=SimpleNamespace(), clock=SimClock(datetime(2026, 12, 8, 9, 0, tzinfo=KST), manual=True))
    assert not e.interactive and not e.notifier.enabled
    with caplog.at_level(logging.INFO, logger="orders"):
        e.om._log("info", "가짜 매도 체결")
    assert not [r for r in caplog.records if r.levelno >= logging.INFO and "가짜" in r.getMessage()]
    sent = asyncio.run(e.notifier.send("REPORT", "x", throttle_s=0))
    assert sent is False


def test_auto_judge_reruns_after_matrix_version_change(tmp_path, monkeypatch):
    import json as _j
    import config.settings as cs
    from backtest.auto_tune import MATRIX_VERSION, mver
    monkeypatch.setattr(cs, "DATA_DIR", tmp_path)
    e, _ = fake_engine("US")
    act = tmp_path / "active_params_us.json"
    act.write_text(_j.dumps({"generated_at": datetime.now().isoformat(), "matrix_v": mver("US")}))
    (tmp_path / "wf_matrix_us.json").write_text(_j.dumps({"v": MATRIX_VERSION}))
    assert e._active_stale()                       # 12-09: 미국만 버전이 올라감 (인버스 기본) → 미국 표만 다시 계산
    (tmp_path / "wf_matrix_us.json").write_text(_j.dumps({"v": mver("US")}))
    assert not e._active_stale()
    # 12-08 실제: 계산 도중 표만 새 버전으로 저장되고 결정은 예전 것 → 다시 계산해야 한다
    act.write_text(_j.dumps({"generated_at": datetime.now().isoformat()}))
    assert e._active_stale()


def test_after_close_tune_not_repeated_on_restart(tmp_path, monkeypatch):
    import json as _j
    import config.settings as cs
    from backtest.auto_tune import MATRIX_VERSION
    monkeypatch.setattr(cs, "DATA_DIR", tmp_path)
    e, _ = fake_engine("KR")
    e.schedule = SimpleNamespace(close_t=datetime(2026, 12, 8, 15, 30).time())
    e.clock.now = lambda: datetime(2026, 12, 8, 19, 42, tzinfo=KST)
    (tmp_path / "wf_matrix_kr.json").write_text(_j.dumps({"v": MATRIX_VERSION}))
    p = tmp_path / "active_params_kr.json"
    p.write_text(_j.dumps({"generated_at": datetime(2026, 12, 8, 17, 8, tzinfo=KST).isoformat(), "matrix_v": MATRIX_VERSION}))
    assert e._tuned_after_close()                 # 17:08 에 계산 → 19:42 재시작 때 다시 안 함
    p.write_text(_j.dumps({"generated_at": datetime(2026, 12, 8, 6, 31, tzinfo=KST).isoformat(), "matrix_v": MATRIX_VERSION}))
    assert not e._tuned_after_close()             # 장 마감 전 결과면 다시 계산



def test_refresh_account_command_wakes_balance_loop():
    e, _ = fake_engine("US")
    e._acct_wake = asyncio.Event()
    out = asyncio.run(eng_mod.Engine.command(e, "refresh_account"))
    assert out["ok"] and e._acct_wake.is_set() and e._hold_at < 0
