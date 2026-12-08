"""경제 일정 자동 갱신·국내 규칙·리플레이 검증, 시세 데이터 품질."""
import json
from datetime import date, datetime, timedelta, timezone

import pytest

FED_HTML = """
<h4><a id="1">2027 FOMC Meetings</a></h4>
<div class="fomc-meeting__month"><strong>January</strong></div><div class="fomc-meeting__date">26-27</div>
<div class="fomc-meeting__month"><strong>March</strong></div><div class="fomc-meeting__date">16-17*</div>
<div class="fomc-meeting__month"><strong>October</strong></div><div class="fomc-meeting__date">26-27</div>
<div>Monetary Policy Strategy Meeting</div>
<div class="fomc-meeting__month"><strong>November</strong></div><div class="fomc-meeting__date">16-17</div>
<h4><a id="2">2023 FOMC Meetings</a></h4>
<div class="fomc-meeting__month"><strong>Oct/Nov</strong></div><div class="fomc-meeting__date">31-1</div>
"""

ICS = """BEGIN:VCALENDAR
BEGIN:VEVENT
DTSTART;TZID=US-Eastern:20270113T083000
SUMMARY:Consumer Price Index for December 2026
END:VEVENT
BEGIN:VEVENT
DTSTART:20270108T133000Z
SUMMARY:Employment Situation for December
  2026
END:VEVENT
BEGIN:VEVENT
DTSTART:20270114T133000Z
SUMMARY:Producer Price Index for December 2026
END:VEVENT
END:VCALENDAR"""


def test_parse_fed_decision_days_skips_strategy_meeting():
    from core.econ import parse_fed
    got = parse_fed(FED_HTML)
    assert got == ["2023-11-01", "2027-01-27", "2027-03-17", "2027-11-17"]


def test_parse_bls_ics():
    from core.econ import parse_bls_ics
    got = parse_bls_ics(ICS)
    assert got == {"cpi": ["2027-01-13"], "nfp": ["2027-01-08"]}


@pytest.fixture
def data_dir(tmp_path, monkeypatch):
    import backtest.auto_tune as at, backtest.walkforward as wf, config.settings as cs
    import core.econ as ec
    for mod in (at, wf, cs):
        monkeypatch.setattr(mod, "DATA_DIR", tmp_path)
    monkeypatch.setattr(ec, "_extra", None)
    return tmp_path


def test_fetched_calendar_extends_coverage(data_dir):
    import core.econ as ec
    (data_dir / "econ_calendar.json").write_text(json.dumps({"fomc": ["2028-03-15", "2027-10-27"], "cpi": ["2028-01-12"]}), encoding="utf-8")
    ec._extra = None
    assert ec.events(date(2028, 3, 15))["no_entry_after"] is not None
    assert ec.events(date(2027, 10, 27))["no_entry_after"] is None          # 정책 결정 없는 회의는 빼 둔다
    assert ec.covered_until("US") == date(2028, 3, 15)


def test_kr_rules_bok_and_quarterly_expiry(data_dir):
    from core.econ import events
    assert events(date(2027, 1, 14), "KR")["size_factor"] == 0.5             # 금통위
    q = events(date(2027, 3, 11), "KR")                                      # 3월 둘째 목요일: 동시만기
    assert q["size_factor"] == 0.5 and "동시만기" in q["names"][0]
    m = events(date(2027, 2, 11), "KR")                                      # 2월 둘째 목요일: 옵션 만기 알림만
    assert m["size_factor"] == 1.0 and m["names"] == ["옵션 만기"]
    assert events(date(2027, 1, 14), "US")["names"] == []                    # 시장마다 따로


def test_event_check_compares_on_vs_off_only_on_event_days(data_dir):
    from core.econ import event_check
    mat = {"mom_base": {"2026-12-09": 0.001, "2026-12-11": 0.005}, "ev_off": {"2026-12-09": -0.004, "2026-12-11": 0.005}}
    c = event_check("US", mat)
    assert c["days"] == 1 and c["verdict"] == "규칙이 도움" and round(c["diff"], 4) == 0.005


def test_rules_off_keeps_names_without_effect(settings, data_dir):
    from engine import Engine
    from core.clock import KST, SimClock
    settings.mode = "demo"
    settings.risk.event_rules = False
    e = Engine(settings, clock=SimClock(datetime(2027, 1, 14, 8, 0, tzinfo=KST), manual=True))
    try:
        e._apply_events()
        assert e.events_today["names"] and e.risk.event_factor == 1.0 and not e.events_today["rules_on"]
    finally:
        e.db.close()


def test_bar_gaps_counts_missing_minutes_while_held(tmp_path):
    from execution.insights import bar_gaps
    kst = timezone(timedelta(hours=9))
    t0 = datetime(2026, 12, 9, 9, 0, tzinfo=kst)
    recs = [{"k": "bar", "s": "A", "ts": (t0 + timedelta(minutes=i)).isoformat()} for i in range(40) if i not in (25, 26)]
    j = tmp_path / "kr_live_2026-12-09.jsonl"
    j.write_text("\n".join(json.dumps(r) for r in recs), encoding="utf-8")
    g = bar_gaps(j, [{"symbol": "A", "entry_time": (t0 + timedelta(minutes=20)).isoformat(),
                      "exit_time": (t0 + timedelta(minutes=35)).isoformat()}])
    assert g["missing"] == 2 and g["symbols"][0]["symbol"] == "A"


def test_dq_tracks_outage_during_market_hours(settings, clock, data_dir):
    from engine import Engine
    from core.clock import Phase
    settings.mode = "demo"
    e = Engine(settings, clock=clock)
    try:
        e.phase = Phase.TRADING
        conn = type("C", (), {"down_since_mono": 0.0, "connected": True, "reconnects": 0})()
        e._dq_track(conn)
        conn.down_since_mono, conn.connected = 1.0, False
        e.clock.advance(1)
        e._dq_track(conn)
        e.clock.advance(30)
        e._dq_track(conn)
        conn.connected, conn.down_since_mono, conn.reconnects = True, 0.0, 1
        e._dq_track(conn)
        v = e.dq_view()
        assert v["ws_outages"] == 1 and v["ws_down_s"] >= 30
    finally:
        e.db.close()
