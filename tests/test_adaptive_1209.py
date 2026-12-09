"""12-09 저녁: 후보 페이퍼가 껐다 켰다 하던 것, 실전에선 같은 후보(u250), 비교 기간 자동 조정, 안 해 본 전략 먼저."""
import json
import random
from datetime import date, timedelta

import pytest

import backtest.auto_tune as at
import backtest.walkforward as wf
import config.settings as cs
from backtest import explore as ex


@pytest.fixture
def data_dir(tmp_path, monkeypatch):
    for mod in (at, wf, cs):
        monkeypatch.setattr(mod, "DATA_DIR", tmp_path)
    ex._PEEK.clear()
    return tmp_path


def _keys(n, start=date(2026, 8, 3)):
    out, d = [], start
    while len(out) < n:
        if d.weekday() < 5:
            out.append(d.isoformat())
        d += timedelta(days=1)
    return out


# ----------------------------------------------------------------------------------------- 후보 페이퍼
def test_challenger_skips_candidate_identical_in_live_trading(data_dir):
    days = _keys(12)
    mat = {"mom_base": {d: 0.001 for d in days}, "u250_base": {d: 0.003 for d in days},
           "mom_staged": {d: 0.0015 for d in days}}
    (data_dir / "wf_matrix_kr.json").write_text(json.dumps({"matrix": mat}), encoding="utf-8")
    (data_dir / "active_params_kr.json").write_text(json.dumps({"pick": "mom_base"}), encoding="utf-8")
    assert at.live_params(wf.candidates("KR")["u250_base"]) == at.live_params(wf.candidates("KR")["mom_base"])
    assert at.challenger("KR")["name"] == "mom_staged"          # u250_base 는 리플레이 종목 수만 다름 → 건너뜀


def test_challenger_waits_until_every_candidate_is_computed(data_dir):
    days = _keys(12)
    mat = {"mom_base": {d: 0.001 for d in days}, "mom_staged": {d: 0.0015 for d in days},
           "mom_wide": {d: 0.004 for d in days[:5]}}                # 아직 계산 중
    (data_dir / "wf_matrix_kr.json").write_text(json.dumps({"matrix": mat}), encoding="utf-8")
    (data_dir / "active_params_kr.json").write_text(json.dumps({"pick": "mom_base"}), encoding="utf-8")
    (data_dir / "challenger_kr.json").write_text(json.dumps({"name": "mom_staged", "active": "mom_base",
                                                             "params": {}}), encoding="utf-8")
    assert at.challenger("KR")["name"] == "mom_staged"          # 다 끝나기 전엔 어제 고른 후보 유지


# ----------------------------------------------------------------------------------------- 비교 기간
def _tuner():
    s = cs.Settings()
    s.market = "KR"
    s.apply_market_defaults()
    return at.AutoTuner(s)


def test_lookback_stays_60_without_enough_history(data_dir):
    days = _keys(30)
    mat = {"mom_base": {d: 0.001 for d in days}}
    assert _tuner().choose_lookback(mat)[0] == at.LOOKBACK


def test_lookback_shortens_when_regime_changed_recently(data_dir):
    days = _keys(80)
    rng = random.Random(3)
    # 앞 50일은 기본이 잘 되고 뒤 30일은 와이드가 꾸준히 이김 (장세가 바뀜) → 짧은 기간이 더 빨리 갈아탐
    mat = {"mom_base": {}, "mom_wide": {}}
    for i, d in enumerate(days):
        good = i >= 50
        mat["mom_base"][d] = (0.004 if not good else -0.002) + rng.uniform(-0.0005, 0.0005)
        mat["mom_wide"][d] = (-0.003 if not good else 0.006) + rng.uniform(-0.0005, 0.0005)
    t = _tuner()
    lb, note = t.choose_lookback(mat)
    assert lb < at.LOOKBACK and "비교 기간" in note
    assert set(t.lookback_test["res"]) == set(at.LB_OPTIONS)
    assert not (data_dir / "active_params_kr.json").exists()      # 재연은 결정 파일을 안 건드림


def test_lookback_keeps_60_when_no_period_is_clearly_better(data_dir):
    days = _keys(80)
    mat = {"mom_base": {d: 0.002 for d in days}, "mom_wide": {d: 0.001 for d in days}}
    lb, note = _tuner().choose_lookback(mat)
    assert lb == at.LOOKBACK and "유지" in note


# ----------------------------------------------------------------------------------------- 안 해 본 전략
def test_other_entry_families_get_their_own_sweeps_after_anchor_sweep(data_dir):
    body = ex._empty("KR")
    known = {ex.canon("KR", c)[0] for c in ex._sweep("KR", {})} | {ex.canon("KR", {})[0]}
    srcs, fams = [], set()
    for i in range(400):
        c, src, _p = ex.next_combo("KR", body, known, seed=i)
        k = ex.canon("KR", c)[0]
        body["combos"][k] = {"ov": c, "st": "done", "row": {}}
        srcs.append(src)
        if src.startswith("fam:"):
            fams.add(src)
    assert {"fam:눌림 재돌파", "fam:시초 돌파", "fam:VWAP 회복"} <= fams      # 지금 쓰는 방식 말고도 값 하나씩 바꿔 봄
    assert "novel" in srcs                                            # 사이사이 안 해 본 값도
    cov = ex.coverage("KR", body["combos"])
    assert all(min(v) > 0 for v in cov.values())                      # 400번이면 모든 값이 최소 한 번은 쓰임


def test_novel_combo_targets_least_tested_value():
    fs = ex.space("KR")
    cov = {f["id"]: [5] * len(f["levels"]) for f in fs}
    target = next(f for f in fs if f["id"] == "rvol")
    cov["rvol"][0] = 0                                            # 거래량 1.5배는 한 번도 안 해 봄
    c = ex._novel_combo("KR", random.Random(1), cov)
    st = ex._settings("KR", c)
    assert ex.level_of(st, target) == 0


def test_coverage_counts_only_values_in_use():
    combos = {"a": {"ov": {"strategy.name": "pullback"}, "st": "done"},
              "b": {"ov": {"scanner.min_rvol": 2.0}, "st": "done"},
              "c": {"ov": {"scanner.min_rvol": 2.0}, "st": "error"}}
    cov = ex.coverage("KR", combos)
    fam = cov["fam"]
    assert fam[3] == 1 and fam[0] == 1 and sum(fam) == 2          # 에러 조합은 안 셈
