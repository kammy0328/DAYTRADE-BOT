"""자동 진단: 실제 vs 리플레이 기록으로 원인 나누기 · 동전주(가상) 체결 보정 올리기."""
from backtest.doctor import diagnose, lane_bump


def _h(day, a, r, na=2, nr=2, mode="live"):
    return {"day": day, "actual_pct": a, "replay_pct": r, "actual_trades": na, "replay_trades": nr, "mode": mode}


def test_verdicts():
    assert diagnose([_h("d1", 0.01, 0.01)])["verdict"] == "기록 부족"
    ok = [_h(f"d{i}", 0.002, 0.003) for i in range(5)]
    assert diagnose(ok)["verdict"] == "정상"
    regime = [_h(f"d{i}", -0.004, -0.003) for i in range(5)]
    assert diagnose(regime)["verdict"] == "시장 국면"
    missed = [_h(f"d{i}", -0.003, 0.004, na=0, nr=3) for i in range(5)]
    assert diagnose(missed)["verdict"] == "신호를 놓침"
    fills = [_h(f"d{i}", -0.003, 0.002, na=3, nr=3) for i in range(5)]
    d = diagnose(fills, penalty=1)
    assert d["verdict"] == "체결 차이" and "1틱" in d["action"]


def test_lane_bump_waits_and_caps():
    hist = [_h(f"2026-11-{i:02d}", -0.004, 0.0, mode="paper") for i in range(1, 8)]
    assert lane_bump(hist, {}) is None                                  # 7번뿐
    hist.append(_h("2026-11-08", -0.004, 0.0, mode="paper"))
    assert lane_bump(hist, {"replay_pen": 0}) == 1
    assert lane_bump(hist, {"replay_pen": 1, "lane_bump_day": "2026-11-08"}) is None   # 올린 뒤 5번 더 쌓일 때까지
    more = hist + [_h(f"2026-11-{i:02d}", -0.004, 0.0, mode="paper") for i in range(9, 14)]
    assert lane_bump(more, {"replay_pen": 1, "lane_bump_day": "2026-11-08"}) == 2
    assert lane_bump(more, {"replay_pen": 3}) is None                    # 3틱이 상한
    good = [_h(f"2026-11-{i:02d}", 0.001, 0.001, mode="paper") for i in range(1, 12)]
    assert lane_bump(good, {}) is None


def test_compare_today_lane_bumps_penalty(tmp_path, monkeypatch):
    import json
    import backtest.auto_tune as at, backtest.walkforward as wf, config.settings as cs
    for mod in (at, wf, cs):
        monkeypatch.setattr(mod, "DATA_DIR", tmp_path)
    from config.settings import load_settings
    t = at.AutoTuner(load_settings("paper", market="KR", lane="penny"))
    days = [f"2026-11-{i:02d}" for i in range(1, 10)]
    t.save({"pn_base": {d: 0.003 for d in days}}, {"pn_base": {d: {"trades": 2} for d in days}}, 0)
    reps = [t.compare_today(d, "pn_base", -0.002, 2, {}, live=False) for d in days]
    assert [r.get("lane_bump") for r in reps].count(1) == 1 and reps[7]["lane_bump"] == 1   # 8번째에 한 번만
    assert t.penalty_ticks() == 1
    cal = json.loads((tmp_path / "exec_calib_kr_penny.json").read_text(encoding="utf-8"))
    assert cal["lane_bump_day"] == days[7] and reps[-1]["doctor"]["verdict"] == "체결 차이"
