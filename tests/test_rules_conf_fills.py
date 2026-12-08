"""경제 일정 규칙 방식, 변동성 수량 조절, 자동 판단 신뢰도, 시간대별 체결 품질, 이상 체결 알림, 자산 손익 나누기."""
import json
from datetime import date, datetime, time, timedelta, timezone

KST = timezone(timedelta(hours=9))


def test_rules_for_modes():
    from core.econ import events, rules_for
    ev = events(date(2026, 12, 9))                                   # FOMC
    assert [w["kind"] for w in rules_for(ev, "day_half", KST)] == ["half", "block"]
    sk = rules_for(events(date(2026, 12, 10)), "open_skip", KST)     # CPI: 개장(09:30) 직후 30분 쉼
    assert sk[0]["kind"] == "block" and sk[0]["start"] == time(9, 30) and sk[0]["end"] == time(10, 0)
    oh = rules_for(events(date(2026, 12, 10)), "open_half", KST)
    assert oh[0]["kind"] == "half" and oh[0]["end"] == time(10, 30)
    assert rules_for(ev, "off", KST) == []
    kr = rules_for(events(date(2027, 1, 14), "KR"), "open_skip", KST)   # 금통위: 10:00~10:30
    assert kr[0]["start"] == time(10, 0)


def test_event_check_reports_best_mode():
    from core.econ import event_check
    d = "2026-12-10"
    mat = {"mom_base": {d: 0.001}, "ev_off": {d: -0.002}, "ev_open_skip": {d: 0.003}, "ev_open_half": {d: 0.0}}
    c = event_check("US", mat)
    assert c["best"] == "open_skip" and set(c["modes"]) == {"day_half", "off", "open_skip", "open_half"}


def test_intraday_vol_and_vol_factor(settings, clock):
    from engine import Engine
    settings.mode = "demo"
    e = Engine(settings, clock=clock)
    try:
        st = next(iter(e.regime.indices.values()))
        st.spark1 = [100 * (1 + (0.003 if i % 2 else -0.003)) for i in range(40)]       # 1분마다 ±0.3% 흔들림
        e.s.risk.vol_scale, e.s.risk.vol_cap = True, 0.001
        e._update_vol()
        assert e.risk.vol_factor == 0.5 and "변동성" in e.risk.vol_reason
        q_half = e.risk.size(10_000, 9_800, 1e9)
        e.s.risk.vol_scale = False
        e._update_vol()
        assert e.risk.vol_factor == 1.0 and e.risk.size(10_000, 9_800, 1e9) >= q_half * 2 - 1
    finally:
        e.db.close()


def test_confidence_blocks_lucky_candidate(tmp_path, monkeypatch, settings):
    import backtest.auto_tune as at
    import backtest.walkforward as wf
    monkeypatch.setattr(at, "DATA_DIR", tmp_path)
    monkeypatch.setattr(wf, "DATA_DIR", tmp_path)
    days = [f"2026-11-{d:02d}" for d in range(1, 26)]
    base = {d: 0.0005 for d in days}
    lucky = dict(base)
    lucky[days[3]] = 0.03                                             # 하루만 크게 이긴 후보
    steady = {d: 0.0012 for d in days}                                # 매일 조금씩 나은 후보
    t = at.AutoTuner.__new__(at.AutoTuner)
    t.market, t.status = "KR", ""
    r = t.decide({"mom_base": base, "mom_wide": lucky})
    assert r["pick"] == "mom_base" and "신뢰도" in r["why"]
    r = t.decide({"mom_base": base, "mom_wide": lucky, "mom_staged": steady})
    assert r["pick"] == "mom_staged"


def test_entry_slip_buckets(tmp_path):
    from execution.insights import entry_slip_day, strict_buckets
    j = tmp_path / "kr_live_2026-12-09.jsonl"
    t = datetime(2026, 12, 9, 9, 5, tzinfo=KST)
    j.write_text("\n".join(json.dumps({"t": (t + timedelta(minutes=i)).isoformat(), "k": "fill", "purpose": "ENTRY", "ticks": 3})
                           for i in range(9)) + "\n" + json.dumps({"t": t.isoformat(), "k": "fill", "purpose": "EXIT", "ticks": 9}),
                 encoding="utf-8")
    day = entry_slip_day(j, KST)
    assert day == {"09:00": [9, 27.0]}
    strict, stats = strict_buckets({"2026-12-09": day})
    assert strict == ["09:00"] and stats["09:00"]["avg"] == 3.0


async def test_odd_fill_alert_and_strict_spread(settings, clock):
    from broker.paper_broker import PaperBroker
    from core.models import EntrySignal, Tick
    from execution.order_manager import OrderManager
    from execution.portfolio import Portfolio
    from execution.risk_manager import RiskManager
    pf = Portfolio(settings)
    paper = PaperBroker(settings, clock, cash=50_000_000)
    last = {}
    om = OrderManager(settings, paper, pf, RiskManager(settings, pf, clock), clock, last_price=last.get)
    paper.on_order_update = om.on_broker_update
    alerts = []
    om.on_alert = lambda k, m: alerts.append((k, m))
    om.on_slippage = lambda *a: None
    om.odd_alert = True
    last["A"] = 10_000
    paper.on_market_tick(Tick("A", 10_000, 0, clock.now()))
    o = await om.submit_entry(EntrySignal("A", 9_900, None, "t"), 10, 9_700)    # 신호가 9,900 → 10,010 체결 (11틱)
    import asyncio
    for _ in range(8):
        await asyncio.sleep(0)
    paper.on_market_tick(Tick("A", 9_990, 10_000, clock.now()))
    for _ in range(8):
        await asyncio.sleep(0)
    assert o.filled_qty > 0 and any(k == "ODD_FILL" for k, _ in alerts)


def test_asset_parts_split_fx_from_stock():
    from execution.asset_track import split_parts, fx_exposure
    # 달러 현금 $1,000 + 미국 주식 10주($35.71/주, 달러 가격은 그대로), 환율 1,400 → 1,401
    prev = {"total": 1_000 * 1_400 + 10 * 50_000, "holds": {"US:A": [10.0, 50_000.0, 50_000.0]}, "usd": 1_000, "fx": 1_400}
    p1 = 50_000 * 1_401 / 1_400
    cur = {"total": 1_000 * 1_401 + 10 * p1, "holds": {"US:A": [10.0, p1, p1]}, "usd": 1_000, "fx": 1_401}
    parts, flow = split_parts(prev, cur, 0.0)
    assert abs(parts["fx"] - (1_000 + 10 * 50_000 / 1_400)) < 1e-6 and abs(parts["stock"]) < 1e-6 and flow == 0
    ex = fx_exposure(cur)
    assert abs(ex["usd"] - (1_000 + 10 * 50_000 / 1_400)) < 1e-6 and abs(ex["per10"] - ex["usd"] * 10) < 1e-9


def test_render_telegram_html():
    from notify.telegram import render
    t = render("BRIEF", "[미국] 개장 10분 전 브리핑\n전략: 눌림 <재돌파>\n[구역]\n- 하나\n합계: +1원", "live")
    assert t.startswith("🔔 <b>개장 10분 전 브리핑</b>") and "단타봇 · 미국 · 실거래" in t
    assert "<b>전략</b>  눌림 &lt;재돌파&gt;" in t and "<b>▍구역</b>" in t and "• 하나" in t and "<b>합계: +1원</b>" in t


def test_runner_tg_send_not_shadowed():
    import main
    assert callable(getattr(main.Runner, "_tg_send")) and not hasattr(main.Runner, "_tg")


async def test_open_protect_skips_wide_spread(settings, clock):
    from datetime import timedelta
    from broker.paper_broker import PaperBroker
    from core.models import EntrySignal, Tick
    from execution.order_manager import OrderManager
    from execution.portfolio import Portfolio
    from execution.risk_manager import RiskManager
    pf = Portfolio(settings)
    paper = PaperBroker(settings, clock, cash=50_000_000)
    om = OrderManager(settings, paper, pf, RiskManager(settings, pf, clock), clock, last_price=lambda s: 10_000)
    paper.on_market_tick(Tick("A", 10_000, 0, clock.now()))

    async def book(sym):
        return {"ask": 10_030, "bid": 10_000}               # 스프레드 0.3%: 평소(0.4%)엔 통과, 보호 중(0.2%)엔 막힘
    om._book = book
    om.protect_until = clock.now() + timedelta(minutes=5)
    assert om.protecting() and await om.submit_entry(EntrySignal("A", 10_000, None, "t"), 1, 9_700) is None
    om.protect_until = clock.now() - timedelta(seconds=1)
    assert await om.submit_entry(EntrySignal("A", 10_000, None, "t"), 1, 9_700) is not None


def test_alloc_no_fx_advice_once_target_covered(tmp_path):
    # 12-08 실제: 알림대로 달러를 채웠는데 '채우기·환전' 알림이 그대로 남던 문제
    from tests.test_allocation import Eng, Saver, _alloc
    kr = Eng("KR", "live", 3_000_000, 6_000_000, saver=Saver())
    us = Eng("US", "live", 75.61, 75.61, fund=None, fx=1320.0)
    us.s.risk.capital_max = True
    al = _alloc(tmp_path, [1350.0] * 260)
    assert any(i["key"] == "us_short" for i in al.check({"KR": kr, "US": us}))
    us.account["buying_power"] = us.s.risk.capital = 1_000.0           # 환전해서 목표($700)보다 많아짐
    kr.account["buying_power"] = 6_000_000 - (1_000 - 75.61) * 1_320
    items = al.check({"KR": kr, "US": us})
    assert not any(i["key"] == "us_short" for i in items) and not (us.cap_plan and "채우기" in us.cap_plan["title"])


def test_tuner_hold_waits_while_other_market_busy():
    from backtest.auto_tune import _hold
    seq = iter([True, True, False])
    notes = []
    _hold(lambda: next(seq), notes.append, step=0.0)
    assert notes == [True, False]
    _hold(lambda: False, notes.append, step=0.0)
    assert notes == [True, False]                                    # 한가하면 바로 지나감, 알림 없음


def test_challenger_ignores_half_computed_matrix(tmp_path, monkeypatch):
    import json as _j
    import backtest.auto_tune as at
    monkeypatch.setattr(at, "DATA_DIR", tmp_path)
    days = [f"2026-11-{d:02d}" for d in range(1, 11)]
    (tmp_path / "active_params_us.json").write_text(_j.dumps({"pick": "pb_default"}))
    (tmp_path / "wf_matrix_us.json").write_text(_j.dumps({"matrix": {"mom_base": {d: 0.001 for d in days}}}))
    assert at.challenger("US") is None                       # 지금 전략 줄이 아직 없음 → 고르지 않음
    (tmp_path / "challenger_us.json").write_text(_j.dumps({"name": "mom_morning", "label": "x", "params": {}}))
    assert at.challenger("US")["name"] == "mom_morning"     # 지난번 결과
    mat = {"pb_default": {d: 0.0 for d in days}, "mom_base": {d: 0.001 for d in days}, "mom_wide": {days[0]: 0.5}}
    (tmp_path / "wf_matrix_us.json").write_text(_j.dumps({"matrix": mat}))
    assert at.challenger("US")["name"] == "mom_base"        # 반쪽짜리 mom_wide 는 빼고
