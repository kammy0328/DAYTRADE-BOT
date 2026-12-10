"""주간 AI 진단, 손절 사후 분석, 시간대별 성적, 자주 진 종목 제외, 미국 경제 일정."""
import asyncio
import json
from datetime import date, datetime, time, timedelta, timezone

import pytest

KST = timezone(timedelta(hours=9))


def test_stop_followup_detects_recovery_after_stop(tmp_path):
    from execution.insights import stop_followup_day, stop_summary
    j = tmp_path / "kr_live_2026-12-09.jsonl"
    t0 = datetime(2026, 12, 9, 10, 0, tzinfo=KST)
    lines = []
    for i in range(70):                                 # 손절(10:00) 뒤 20분에 매수가(10,000) 회복
        px = 9_800 + i * 12
        lines.append({"t": (t0 + timedelta(minutes=i)).isoformat(), "k": "bar", "s": "A",
                      "ts": (t0 + timedelta(minutes=i)).isoformat(), "o": px, "h": px + 5, "l": px - 5, "c": px})
    j.write_text("\n".join(json.dumps(x) for x in lines), encoding="utf-8")
    rows = [{"day": "2026-12-09", "mode": "live", "symbol": "A", "name": "에이", "reason": "STOP_LOSS",
             "entry_time": (t0 - timedelta(minutes=10)).isoformat(), "exit_time": t0.isoformat(),
             "entry_price": 10_000, "exit_price": 9_800},
            {"day": "2026-12-09", "mode": "live", "symbol": "B", "reason": "TAKE_PROFIT", "entry_time": t0.isoformat(),
             "exit_time": t0.isoformat(), "entry_price": 1, "exit_price": 2}]
    recs = stop_followup_day(rows, j)
    assert len(recs) == 1 and recs[0]["recovered"] and 15 <= recs[0]["mins_to_back"] <= 20
    s = stop_summary(recs)
    assert s["n"] == 1 and s["recovered_pct"] == 1.0


class DB:
    def __init__(self, rows):
        self.rows = rows

    def _query(self, sql, args=()):
        return self.rows


def test_time_table_buckets_by_local_half_hour_and_weekday():
    from execution.insights import time_table
    rows = [{"mode": "live", "entry_time": "2026-12-09T09:12:00+09:00", "entry_price": 1000, "qty": 10, "net": 100},
            {"mode": "live", "entry_time": "2026-12-09T09:40:00+09:00", "entry_price": 1000, "qty": 10, "net": -50},
            {"mode": "paper", "entry_time": "2026-12-10T09:20:00+09:00", "entry_price": 1000, "qty": 10, "net": 30}]
    t = time_table(DB(rows), "KR", 60)
    h = {r["k"]: r for r in t["hours"]}
    assert h["09:00"]["live"]["n"] == 1 and h["09:00"]["paper"]["n"] == 1 and h["09:30"]["live"]["win"] == 0
    assert {r["k"] for r in t["weekdays"]} == {"수", "목"}


def test_losing_symbols_rule():
    from execution.insights import losing_symbols
    lose = [{"symbol": "A", "name": "에이", "net": -100, "entry_price": 1000, "qty": 10}] * 3
    mixed = [{"symbol": "B", "name": "비", "net": -100, "entry_price": 1000, "qty": 10}] * 2 + \
            [{"symbol": "B", "name": "비", "net": 300, "entry_price": 1000, "qty": 10}] * 2
    out = losing_symbols(DB(lose + mixed))
    assert list(out) == ["A"] and out["A"]["n"] == 3


def test_econ_rules_for_fomc_cpi_and_opex():
    from core.econ import events
    f = events(date(2026, 12, 9))
    assert f["size_factor"] == 0.5 and f["no_entry_after"] == time(13, 30) and f["flatten_at"] == time(13, 50)
    c = events(date(2026, 12, 10))
    assert c["size_factor"] == 0.5 and c["no_entry_after"] is None
    o = events(date(2026, 12, 18))                                   # 12월 셋째 금요일: 쿼드러플 위칭 (알림만)
    assert o["size_factor"] == 1.0 and "쿼드러플" in o["names"][0]
    assert events(date(2028, 3, 1))["stale"]


def test_risk_event_factor_and_no_entry(settings, clock):
    from core.clock import Phase
    from execution.portfolio import Portfolio
    from execution.risk_manager import RiskManager
    r = RiskManager(settings, Portfolio(settings), clock)
    r.armed = True
    q = r.size(10_000, 9_800, 1e9)
    r.event_rules = [{"kind": "half", "tz": KST, "start": None, "end": None, "reason": "CPI"}]
    assert r.size(10_000, 9_800, 1e9) == max(1, q // 2)
    r.event_rules.append({"kind": "block", "tz": KST, "start": time(9, 0), "end": None, "reason": "FOMC 발표 전 신규 매수 중단"})
    assert r.entry_block("A", Phase.TRADING, False) == "FOMC 발표 전 신규 매수 중단"     # clock 은 10:00 KST
    r.event_rules = [{"kind": "half", "tz": KST, "start": time(9, 0), "end": time(9, 30), "reason": "x"}]
    assert r.event_factor_now() == 1.0                                                     # 창 밖


@pytest.fixture
def data_dir(tmp_path, monkeypatch):
    import backtest.ai_candidates as ac, backtest.auto_tune as at, backtest.walkforward as wf, config.settings as cs
    for mod in (at, wf, cs, ac):
        monkeypatch.setattr(mod, "DATA_DIR", tmp_path)
    return tmp_path


def test_engine_autoblock_and_unblock(settings, data_dir):
    from engine import Engine
    settings.mode = "demo"
    e = Engine(settings)
    try:
        e.db._query = lambda sql, args=(): ([{"symbol": "A", "name": "에이", "net": -100, "entry_price": 1000, "qty": 10}] * 3
                                            if "FROM trades" in sql else [])
        e._refresh_autoblock()
        assert "A" in e.scanner.auto_block and "자주 진 종목" in e.scanner.auto_block["A"]
        e.db._query = type(e.db)._query.__get__(e.db)
        assert e.unblock("A")["ok"] and "A" not in e.scanner.auto_block
    finally:
        e.db.close()


class FakeClaude:
    ready = True
    last_error = ""

    async def ask_json(self, system, user, model, max_tokens, purpose):
        assert "week_by_mode" in user
        return {"summary": "이번 주 실거래 +0.4%", "findings": ["오전 첫 30분 승률이 낮음"],
                "candidates": [{"name": "늦은 진입", "overrides": {"strategy.vol_mult": 5.0, "foo.bar": 1}, "why": "오전 휩쏘"}],
                "watch": ["CPI 날 성적"]}


def test_review_validates_and_stores_candidates(data_dir):
    from intel import review
    rows = [{"mode": "live", "entry_price": 1000, "qty": 10, "net": 40, "reason": "TAKE_PROFIT"},
            {"mode": "paper", "entry_price": 1000, "qty": 10, "net": -20, "reason": "STOP_LOSS"}]
    data = review.build_input("KR", rows, {}, [], "기본", {}, [])
    assert data["week_by_mode"]["live"]["win_rate"] == 1.0
    r = asyncio.run(review.run("KR", FakeClaude(), data))
    assert r["ok"] and r["candidates"][0]["overrides"] == {"strategy.vol_mult": 5.0}      # 허용 목록 밖 키는 버림
    from backtest import ai_candidates
    assert any(k.startswith("ai_w") for k in ai_candidates.active("KR"))


def test_weekly_report_has_review_and_stops():
    from notify.daily_summary import format_weekly
    now = datetime(2026, 12, 12, 9, 10, tzinfo=KST)
    ov = {"rows": [], "review": {"week": "2026-12-12", "markets": {"KR": {"ok": True, "summary": "요약", "candidates": []}}},
          "stops": {"KR": {"live": {"n": 9, "recovered": 5, "recovered_pct": 0.55, "hint": "손절 폭이 좁을 수 있음"}}}}
    txt = format_weekly(ov, now)
    assert "[AI 주간 진단]" in txt and "손절 9회 중" in txt


def test_autoblock_skips_regime_etfs(settings, data_dir):
    """인버스·상승장 ETF 는 국면 대응 수단이라 자주 진 종목 제외에 넣지 않고, 이미 들어 있으면 뺀다 (12-10)."""
    from engine import Engine
    settings.mode = "demo"
    e = Engine(settings)
    try:
        e.s.regime.inverse_symbols = ["INV"]
        e.db.kv_set("autoblock", {"INV": {"name": "인버스", "until": "2099-01-01", "since": "2026-12-10", "reason": "x"}},
                    shared=True)
        e.db._query = lambda sql, args=(): ([{"symbol": s, "name": s, "net": -100, "entry_price": 1000, "qty": 10}
                                             for s in ("A", "INV")] * 3 if "FROM trades" in sql else [])
        e._refresh_autoblock()
        assert "A" in e.scanner.auto_block and "INV" not in e.scanner.auto_block
        e.db._query = type(e.db)._query.__get__(e.db)
        assert "INV" not in (e.db.kv_get("autoblock", {}, shared=True) or {})
    finally:
        e.db.close()
