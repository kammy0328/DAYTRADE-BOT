"""후보 페이퍼: 자동 판단 표를 새로 계산하는 중에도 지난번 후보로 이어서 켜고, 계산은 '지금 vs 2등' 먼저."""
import json
from types import SimpleNamespace


def test_last_cand_from_cand_db(tmp_path, monkeypatch):
    import main
    from storage.logger_db import LoggerDB
    monkeypatch.setattr(main, "DATA_DIR", tmp_path)
    assert main.Runner._last_cand(SimpleNamespace(), "US") is None            # 후보 DB 가 없으면 없음
    db = LoggerDB(str(tmp_path / "daytrade_us_cand.sqlite3"), "paper")
    db.kv_set("cand_info", {"name": "mom_morning", "label": "모멘텀 돌파 (오전만)", "score": 0.0128, "days": 40,
                            "active_label": "눌림 재돌파", "active_score": 0.0256})
    db.close()
    ch = main.Runner._last_cand(SimpleNamespace(), "US")
    assert ch["name"] == "mom_morning" and ch["params"] and ch["days"] == 40
    db = LoggerDB(str(tmp_path / "daytrade_us_cand.sqlite3"), "paper")
    db.kv_set("cand_info", {"name": "없는_후보"})
    db.close()
    assert main.Runner._last_cand(SimpleNamespace(), "US") is None            # 지금 후보 목록에 없으면 쓰지 않음


def test_tuner_computes_default_active_challenger_first(tmp_path, monkeypatch):
    import backtest.auto_tune as at, backtest.walkforward as wf, config.settings as cs
    for mod in (at, wf, cs):
        monkeypatch.setattr(mod, "DATA_DIR", tmp_path)
    from config.settings import load_settings
    t = at.AutoTuner(load_settings("paper", market="US"))
    (tmp_path / "active_params_us.json").write_text(json.dumps({"pick": "pb_default"}), encoding="utf-8")
    (tmp_path / "challenger_us.json").write_text(json.dumps({"name": "mom_morning"}), encoding="utf-8")
    order = list(t._ordered(wf.candidates("US")))
    assert order[:3] == ["mom_base", "pb_default", "mom_morning"] and len(order) == len(wf.candidates("US"))
