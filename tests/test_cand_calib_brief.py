"""후보 전략 페이퍼, 페이퍼 비교 체결 보정, 개장 전 브리핑, 설치 점검."""
import json

import pytest


@pytest.fixture
def data_dir(tmp_path, monkeypatch):
    import backtest.auto_tune as at, backtest.walkforward as wf, config.settings as cs
    for mod in (at, wf, cs):
        monkeypatch.setattr(mod, "DATA_DIR", tmp_path)
    return tmp_path


def test_challenger_is_best_other_than_active(data_dir):
    from backtest.auto_tune import challenger
    days = [f"2026-11-{d:02d}" for d in range(10, 22)]
    mat = {"mom_base": {d: 0.001 for d in days}, "mom_wide": {d: 0.002 for d in days}, "mom_staged": {d: 0.0015 for d in days}}
    (data_dir / "wf_matrix_kr.json").write_text(json.dumps({"matrix": mat}), encoding="utf-8")
    (data_dir / "active_params_kr.json").write_text(json.dumps({"pick": "mom_wide"}), encoding="utf-8")
    ch = challenger("KR")
    assert ch["name"] == "mom_staged" and ch["active"] == "mom_wide" and ch["params"]["risk.exit_mode"] == "staged"


def test_load_settings_applies_given_decision_not_file(data_dir):
    from config.settings import load_settings
    (data_dir / "active_params_kr.json").write_text(json.dumps(
        {"generated_at": "2099-01-01T00:00:00", "pick": "mom_wide", "params": {"scanner.change_max": 0.2}}), encoding="utf-8")
    s = load_settings("paper", market="KR", active={"pick": "mom_staged", "params": {"risk.exit_mode": "staged"}, "trade": True})
    assert s.wf_pick == "mom_staged" and s.risk.exit_mode == "staged" and s.scanner.change_max != 0.2


class DB:
    def __init__(self, rows):
        self.rows = rows

    def _query(self, sql, args=()):
        return self.rows


def _pair(i, le, pe, lx, px):
    t = f"2026-12-09T09:{10 + i:02d}:00+09:00"
    return [{"mode": "live", "symbol": f"S{i}", "entry_time": t, "entry_price": le, "exit_price": lx},
            {"mode": "paper", "symbol": f"S{i}", "entry_time": t, "entry_price": pe, "exit_price": px}]


def test_paper_calibration_moves_one_tick_at_a_time(data_dir):
    from backtest.auto_tune import calibrate_from_paper
    (data_dir / "exec_calib_kr.json").write_text(json.dumps({"penalty_ticks": 1}), encoding="utf-8")
    rows = [r for i in range(10) for r in _pair(i, 10_030, 10_000, 10_000, 10_030)]   # 매수·매도 모두 실거래가 3틱 불리
    r = calibrate_from_paper("KR", DB(rows), "2026-12-09")
    assert r["n"] == 20 and r["paper_pen"] == 2 and r["penalty_ticks"] == 2 and r["changed"]   # 1 → 목표 4, 하루 1틱만
    cal = json.loads((data_dir / "exec_calib_kr.json").read_text(encoding="utf-8"))
    assert cal["replay_pen"] == 1


def test_few_pairs_keep_replay_calibration(data_dir):
    from backtest.auto_tune import calibrate_from_paper
    (data_dir / "exec_calib_kr.json").write_text(json.dumps({"penalty_ticks": 1, "replay_pen": 1}), encoding="utf-8")
    rows = _pair(0, 10_050, 10_000, 10_000, 10_050)
    r = calibrate_from_paper("KR", DB(rows), "2026-12-09")
    assert r["penalty_ticks"] == 1 and not r["changed"]


def test_brief_text_has_strategy_capital_and_last_day(settings, data_dir):
    from engine import Engine
    settings.mode = "demo"
    e = Engine(settings)
    try:
        txt = e.brief_text()
        assert "개장 10분 전 브리핑" in txt and "운용" in txt and "전략:" in txt
    finally:
        e.db.close()


def test_selfcheck_finds_missing_and_broken_files(tmp_path, monkeypatch):
    from core import selfcheck
    (tmp_path / "_internal").mkdir()
    (tmp_path / "_internal" / "a.bin").write_bytes(b"12345")
    (tmp_path / "_internal" / "b.bin").write_bytes(b"1")
    man = {"files": [{"p": "_internal/a.bin", "s": 5}, {"p": "_internal/b.bin", "s": 9}, {"p": "_internal/tzdata/x", "s": 3}]}
    (tmp_path / "install_manifest.json").write_text(json.dumps(man), encoding="utf-8")
    n, ex = selfcheck.check_manifest(tmp_path)
    assert n == 2 and "_internal/tzdata/x" in ex
    monkeypatch.setattr(selfcheck, "app_dir", lambda: tmp_path)
    assert any("2개" in i for i in selfcheck.run())
