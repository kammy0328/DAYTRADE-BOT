"""봇에게 묻기, 막힌 신호 사후 확인, 장 마감 점검, 정규장 기준 시장 필터."""
import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

KST = timezone(timedelta(hours=9))


def test_build_context_has_state_and_no_secrets(settings, clock, tmp_path):
    from engine import Engine
    from intel.ask import build_context
    settings.mode = "demo"
    e = Engine(settings, clock=clock)
    try:
        r = SimpleNamespace(engines={"KR": e}, paper_engines={}, cand_engines={},
                            _extras=lambda: {"assets": {"total": 1, "api_key": "sk-ant-xxxxxxxx"}}, alloc=None)
        ctx = build_context(r, tmp_path)
        body = json.loads(ctx)
        k = body["시장별"]["KR"]
        assert "장 상태" in k and "시장 필터" in k and "감시 종목" in k
        assert "sk-ant" not in ctx and "api_key" not in ctx
    finally:
        e.db.close()


async def test_asker_keeps_short_history():
    from intel.ask import Asker
    seen = []

    class C:
        last_error, daily_usd = "", 1.0

        async def ask_text(self, system, messages, model, max_tokens, purpose):
            seen.append(messages)
            return f"답 {len(messages)}"

        def usage(self):
            return {"usd": 0.01}
    a = Asker()
    for i in range(8):
        r = await a.ask(C(), f"질문 {i}", "{}")
    assert r["ok"] and len(a.history) == 6 and len(seen[-1]) == 13       # 6번의 주고받기 + 이번 질문
    assert (await a.ask(C(), "  ", "{}"))["ok"] is False


async def test_asker_reports_error():
    from intel.ask import Asker

    class C:
        last_error, daily_usd = "오늘 Claude 사용 한도", 1.0

        async def ask_text(self, *a, **k):
            return None
    r = await Asker().ask(C(), "왜 안 사?", "{}")
    assert not r["ok"] and "한도" in r["msg"]


def _journal(tmp_path):
    t0 = datetime(2026, 12, 8, 10, 0, tzinfo=timezone(timedelta(hours=-5)))
    rows = [{"t": t0.isoformat(), "k": "phase", "to": "TRADING"},
            {"t": t0.isoformat(), "k": "signal", "s": "A", "name": "에이", "px": 100.0, "stop_hint": 99.0, "block": "RVOL 부족"},
            {"t": (t0 + timedelta(minutes=5)).isoformat(), "k": "signal", "s": "A", "px": 100.5, "block": "RVOL 부족"},   # 15분 안 → 한 번만
            {"t": t0.isoformat(), "k": "regime", "locked": True}]
    for i in range(10):
        ts = t0 + timedelta(minutes=i + 1)
        rows.append({"t": ts.isoformat(), "k": "bar", "s": "A", "ts": ts.isoformat(), "h": 100 + i * 0.2, "l": 99.8, "c": 100 + i * 0.2})
    p = tmp_path / "us_live_2026-12-08.jsonl"
    p.write_text("\n".join(json.dumps(r) for r in rows), encoding="utf-8")
    return p


def test_missed_day_target_first(tmp_path):
    from execution.insights import day_blocks, missed_day, missed_summary
    p = _journal(tmp_path)
    recs = missed_day(p, "2026-12-08")
    assert len(recs) == 1 and recs[0]["first"] == "target" and recs[0]["block"] == "RVOL 부족"   # 101.5 에 먼저 닿음
    sm = missed_summary(recs)
    assert sm["rows"][0]["target_first"] == 1
    jb = day_blocks(p)
    assert jb["signals"] == 2 and jb["blocked"] == 2 and jb["lock_min"] == 1


def test_regime_ignores_premarket_bars(settings, clock):
    from market_data.regime_filter import RegimeFilter
    settings.market = "US"
    settings.apply_market_defaults()
    rf = RegimeFilter(settings, None, None, clock)
    st = next(iter(rf.indices.values()))
    et = timezone(timedelta(hours=-5))
    day = datetime(2026, 12, 8, tzinfo=et)
    # 프리마켓 04:00~09:29 는 높게, 정규장 09:30~ 은 조금 낮게 → 프리마켓을 넣으면 이평 아래로 잠긴다
    bars = [{"t": day.replace(hour=4) + timedelta(minutes=i), "c": 101.0} for i in range(330)]
    bars += [{"t": day.replace(hour=9, minute=30) + timedelta(minutes=i), "c": 100.0} for i in range(20)]
    now = day.replace(hour=9, minute=50)
    rf._rebuild_5m(st, bars, now)
    assert st.below_count == 0 and st.ma5 is None                      # 정규장 봉 3개뿐 → 이평 없음, 잠금 없음
    settings.regime.rth_only = False
    rf._rebuild_5m(st, bars, now)
    assert st.below_count >= 3


def test_day_check_text(settings, clock, tmp_path, monkeypatch):
    import main
    from engine import Engine
    monkeypatch.setattr(main, "DATA_DIR", tmp_path)
    (tmp_path / "journal").mkdir()
    settings.mode = "demo"
    e = Engine(settings, clock=clock)
    try:
        day = e.day.isoformat()
        (tmp_path / "journal" / f"kr_live_{day}.jsonl").write_text(json.dumps(
            {"t": clock.now().isoformat(), "k": "signal", "s": "A", "px": 1000, "block": "RVOL 부족"}), encoding="utf-8")
        r = main.Runner.__new__(main.Runner)
        txt = main.Runner.day_check_text(r, "KR", e, day)
        assert "장 마감 점검" in txt and "신호: 1번 · 막힘 1번 (RVOL 부족 1)" in txt and "내일 전략" in txt
    finally:
        e.db.close()


def test_missed_candidates_only_when_blocked_signals_kept_rising(tmp_path):
    from backtest import missed_candidates as mc
    recs = [{"day": f"2026-11-{d:02d}", "block": "RVOL 부족", "first": "target" if i % 4 else "stop", "close_after": 0.004,
             "t": f"2026-11-{d:02d}T10:0{i}"} for d in range(1, 7) for i in range(4)]
    (tmp_path / "missed_us.json").write_text(json.dumps({"recs": recs}), encoding="utf-8")
    assert mc.active("US", tmp_path) == {"miss_rvol15": {"scanner.min_rvol": 1.5}}      # 24번 중 목표 먼저 18 · 손절 먼저 6
    recs = [{**r, "first": "stop"} for r in recs]
    (tmp_path / "missed_us.json").write_text(json.dumps({"recs": recs}), encoding="utf-8")
    assert mc.active("US", tmp_path) == {}                                                # 손절 먼저가 많으면 넣지 않음


async def test_telegram_plain_text_goes_to_ask():
    import asyncio
    import time
    from notify.telegram_control import TelegramControl
    tg = TelegramControl("t", "1", {})
    sent, asked = [], []

    async def reply(t):
        sent.append(t)

    async def on_ask(q, clear):
        asked.append((q, clear))
        return {"ok": True, "answer": "시장 필터가 잠겨 있습니다"}
    tg.reply, tg.on_ask = reply, on_ask
    now = int(time.time())
    assert await tg.handle({"chat": {"id": 1}, "text": "지금 왜 안 사?", "date": now}) == "(묻기)"
    assert await tg.handle({"chat": {"id": 2}, "text": "남의 대화", "date": now}) is None
    await tg.handle({"chat": {"id": 1}, "text": "/new", "date": now})
    for _ in range(5):
        await asyncio.sleep(0)
    assert asked == [("지금 왜 안 사?", False), ("", True)] and "시장 필터가 잠겨 있습니다" in sent


def test_is_busy_uses_clock_not_stale_phase(settings, clock):
    from core.clock import Phase
    from engine import Engine
    settings.mode = "demo"
    e = Engine(settings, clock=clock)                 # clock: 평일 10:00 KST
    try:
        e.phase = Phase.CLOSED                         # 첫 틱 전 상태
        assert e._is_busy()
    finally:
        e.db.close()


async def test_asker_continues_when_cut():
    from intel.ask import Asker
    calls = []

    class C:
        last_error, daily_usd, last_stop = "", 1.0, ""

        async def ask_text(self, system, messages, model, max_tokens, purpose):
            calls.append(messages)
            self.last_stop = "max_tokens" if len(calls) == 1 else "end_turn"
            return "앞부분 " if len(calls) == 1 else " 뒷부분."

        def usage(self):
            return {"usd": 0.0}
    r = await Asker().ask(C(), "왜 안 사?", "{}")
    assert r["answer"] == "앞부분 뒷부분." and calls[1][-1] == {"role": "assistant", "content": "앞부분"}
