"""실거래 안전장치: 실제가 같은 날 리플레이를 못 따라가면 수량 절반 → 신규 매수 멈춤, 돌아오면 원래대로."""
from backtest.doctor import live_guard


def _h(gaps, mode="live", rep=0.002):
    return [{"day": f"2026-12-{i + 1:02d}", "mode": mode, "replay_pct": rep, "actual_pct": rep + g} for i, g in enumerate(gaps)]


def test_needs_five_live_days():
    g = live_guard(_h([-0.01] * 4))
    assert g["level"] == 0 and "5일부터" in g["text"]


def test_paper_rows_are_ignored():
    assert live_guard(_h([-0.01] * 12, mode="paper"))["level"] == 0


def test_half_then_stop_then_recover():
    g = live_guard(_h([-0.003] * 5))                         # 5일 -1.5%p
    assert g["level"] == 1
    g = live_guard(_h([-0.003] * 10), 1)                     # 10일 -3%p
    assert g["level"] == 2
    g = live_guard(_h([-0.003] * 10 + [0.001] * 5), 2)       # 최근 5일 +0.5%p, 10일 -1%p
    assert g["level"] == 0


def test_market_loss_with_replay_also_losing_does_not_trigger():
    """장이 나빠 리플레이도 똑같이 잃으면 차이가 0 → 안 걸림."""
    rows = [{"day": f"2026-12-{i + 1:02d}", "mode": "live", "replay_pct": -0.01, "actual_pct": -0.011} for i in range(10)]
    assert live_guard(rows)["level"] == 0


def test_middle_band_keeps_half_but_lifts_stop():
    g = live_guard(_h([-0.0016] * 5 + [-0.0015] * 5), 2)    # 5일 -0.75%p, 10일 -1.55%p
    assert g["level"] == 1


def test_engine_applies_guard(monkeypatch, tmp_path):
    from types import SimpleNamespace
    from engine import Engine
    e = SimpleNamespace(mode="live", shadow=False, tuner=SimpleNamespace(calib_path=tmp_path / "c.json"),
                        risk=SimpleNamespace(guard_factor=1.0, auto_hold=""), GUARD_TXT=Engine.GUARD_TXT, alerts=[])
    e._alert = lambda k, m: e.alerts.append(m)
    Engine._apply_guard(e, {"level": 1, "text": "t"}, 0)
    assert e.risk.guard_factor == 0.5 and e.alerts and not e.risk.auto_hold
    Engine._apply_guard(e, {"level": 2, "text": "t"}, 1)
    assert e.risk.auto_hold.startswith("실거래 안전장치")
    Engine._apply_guard(e, {"level": 0, "text": "t"}, 2)
    assert e.risk.guard_factor == 1.0 and e.risk.auto_hold == "" and "풀림" in e.alerts[-1]
    e.mode = "paper"
    Engine._apply_guard(e, {"level": 2, "text": "t"}, 0)
    assert e.risk.auto_hold == ""                            # 페이퍼엔 안 걸림


def test_compare_due_regardless_of_tune_reason(tmp_path):
    """12-10: 미국은 장 마감 계산이 '오늘 성적 채우기'·'시작'으로 돌아 비교가 한 번도 안 남았다."""
    import json
    from datetime import date, datetime, timezone
    from types import SimpleNamespace
    from engine import Engine
    cal = tmp_path / "c.json"
    done = {"v": True}
    e = SimpleNamespace(day=date(2026, 12, 9), tz=timezone.utc,
                        clock=SimpleNamespace(now=lambda: datetime(2026, 12, 9, 21, tzinfo=timezone.utc)),
                        tuner=SimpleNamespace(calib_path=cal, session_done=lambda: done["v"]))
    assert Engine._compare_due(e)                                   # 기록 없음 → 비교
    cal.write_text(json.dumps({"history": [{"day": "2026-12-09"}]}), encoding="utf-8")
    assert not Engine._compare_due(e)                               # 이미 비교함
    cal.write_text("{}", encoding="utf-8")
    done["v"] = False
    assert not Engine._compare_due(e)                               # 장이 아직 안 끝남
    done["v"] = True
    e.day = date(2026, 12, 8)
    assert not Engine._compare_due(e)                               # 지난 날 (오늘 거래일 아님)
