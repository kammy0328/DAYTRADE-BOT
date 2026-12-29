"""12-29: 처음 보는 날짜로 고르고 확인하기. (1) 후보 페이퍼는 만든 뒤 날짜 성적으로 (2) 자리를 기다리는 조합도 매일 새 날짜 계산
(3) 가상 매매를 같은 날 리플레이와 매일 비교. PC 기록: 과거 성적 1등(+19.6%)이 그 뒤 10거래일 -2.5% 였다."""
import json
from datetime import date, timedelta
from types import SimpleNamespace

import pytest

import backtest.auto_tune as at
import backtest.walkforward as wf
import config.settings as cs
from backtest import born
from backtest import explore as ex
from execution import shadow_compare as sc


@pytest.fixture
def data_dir(tmp_path, monkeypatch):
    for mod in (at, wf, cs):
        monkeypatch.setattr(mod, "DATA_DIR", tmp_path)
    ex._PEEK.clear()
    ex._LAST.clear()
    ex._WANT.clear()
    return tmp_path


def _keys(n, start=date(2026, 11, 2)):
    out, d = [], start
    while len(out) < n:
        if d.weekday() < 5:
            out.append(d.isoformat())
        d += timedelta(days=1)
    return out


# ------------------------------------------------------------------------------------------- 후보 고르기
def test_past_winner_that_lost_afterwards_is_not_chosen():
    days = _keys(20)
    base = {d: 0.0 for d in days}
    star = {d: (0.02 if i < 10 else -0.003) for i, d in enumerate(days)}         # 과거 +20%, 새 날짜 -3%
    calm = {d: 0.001 for d in days}
    b = {"star": days[9], "calm": days[9]}
    best, f = born.choose({"star": star, "calm": calm}, base, days, b)
    assert best == "calm" and f["tier"] == "good" and f["n"] == 10
    assert born.choose({"star": star, "calm": calm}, base, days, {k: days[-1] for k in b})[0] == "star"   # 새 날짜가 없으면 예전처럼


def test_when_everyone_lost_the_least_bad_is_chosen_and_never_traded_does_not_count():
    days = _keys(20)
    base = {d: 0.001 for d in days}
    a = {d: (0.01 if i < 10 else -0.002) for i, d in enumerate(days)}
    c = {d: (0.0 if i < 10 else -0.001) for i, d in enumerate(days)}
    b = {k: days[9] for k in ("a", "c", "idle")}
    best, f = born.choose({"a": a, "c": c}, base, days, b)
    assert best == "c" and f["tier"] == "least_bad"
    idle = {d: (0.05 if i < 2 else 0.0) for i, d in enumerate(days)}               # 새 날짜에 한 번도 안 삼 → 우위가 아님
    base0 = {d: 0.0 for d in days}
    calm = {d: 0.0005 for d in days}
    assert born.choose({"idle": idle, "calm": calm}, base0, days, {"idle": days[9], "calm": days[9]})[0] == "calm"


def test_candidate_is_kept_unless_clearly_better():
    days = _keys(20)
    base = {d: 0.0 for d in days}
    rows = {"now": {d: 0.0010 for d in days}, "bit": {d: 0.0012 for d in days}}      # 0.4%p 차이
    b = {k: days[9] for k in rows}
    assert born.choose(rows, base, days, b, "now")[0] == "now"
    rows["bit"] = {d: 0.0020 for d in days}                                          # 2%p 차이
    assert born.choose(rows, base, days, b, "now")[0] == "bit"
    assert born.choose(rows, base, days, b, "gone")[0] == "bit"


def test_born_dates(data_dir):
    body = ex._empty("KR")
    body["promoted"] = {"ex_1": {"ov": {}, "label": "x", "since": "2026-12-11"}}
    ex.save("KR", body)
    ex._PEEK.clear()
    d = born.born_dates("KR", ["mom_wide", "flow_wide", "ex_1", "ai_20261222_1"], "2026-12-28")
    assert d == {"mom_wide": born.BUILTIN, "flow_wide": "2026-12-14", "ex_1": "2026-12-11", "ai_20261222_1": "2026-12-22"}
    d = born.born_dates("KR", ["mom_wide", "brand_new"], "2026-12-30")
    assert d == {"mom_wide": born.BUILTIN, "brand_new": "2026-12-30"}                 # 나중에 생긴 이름은 처음 본 날부터
    assert born.born_dates("KR", ["brand_new"], "2027-01-20") == {"brand_new": "2026-12-30"}


# ------------------------------------------------------------------------------------------- 새 날짜 줄
def _combo(keys, seen, ret, fresh, gap, **kw):
    """seen 일까지 과거 성적, 그 뒤로 fresh 성적."""
    return {"ov": kw.pop("ov", {"scanner.min_rvol": 2.0}), "label": kw.pop("label", "조합"), "st": "wait", "t": 1, "gap": gap,
            "last": keys[seen - 1], "row": {d: ret + 0.0001 * (i % 3) for i, d in enumerate(keys[:seen])},
            "tr": {d: 1 for d in keys[:seen]}, "frow": {d: fresh * (1 + 0.1 * (i % 2)) for i, d in enumerate(keys[seen:])},
            "ftr": {d: 1 for d in keys[seen:]}, **kw}


def test_free_slot_goes_to_the_best_on_new_days_not_on_the_past(data_dir):
    keys = _keys(30)
    base = {d: 0.0 for d in keys}
    body = ex._empty("KR")
    body["combos"] = {"ex_past": _combo(keys, 22, 0.01, -0.002, 0.30, label="과거 1등"),
                      "ex_new": _combo(keys, 22, 0.002, 0.004, 0.05, label="새 날짜 1등", ov={"scanner.min_rvol": 2.5}),
                      "ex_idle": {**_combo(keys, 22, 0.002, 0.0, 0.10), "ftr": {d: 0 for d in keys[22:]}}}
    ex.save("KR", body)
    ex.maintain("KR", {"mom_base": base}, keys)
    b = ex.load("KR")
    assert list(b["promoted"]) == ["ex_new"]                                         # 진 것·안 산 것은 올리지 않는다
    assert b["promoted"]["ex_new"]["since"] == keys[-1]                              # 올린 뒤 새 5일을 처음부터 다시
    v = ex.view("KR")["pool"]
    assert (v["n"], v["judged"], v["ok"]) == (2, 2, 0)


def test_losing_promoted_combo_gives_way_after_ten_days_only_if_someone_is_better(data_dir):
    keys = _keys(35)
    base = {d: 0.001 for d in keys}
    lose = {d: 0.0 for d in keys}
    for better in (False, True):
        ex._PEEK.clear()
        body = ex._empty("KR")
        body["promoted"] = {"ex_old": {"ov": {}, "label": "오래된 것", "since": keys[22]}}         # 올린 뒤 12일, 기본보다 못함
        body["combos"] = {"ex_old": {"ov": {}, "label": "오래된 것", "st": "promoted", "t": 0, "row": lose, "tr": {}},
                          "ex_w": _combo(keys, 25, 0.002, 0.004 if better else -0.004, 0.05, label="줄에 있던 것")}
        ex.save("KR", body)
        ex.maintain("KR", {"mom_base": base, "ex_old": lose}, keys)
        b = ex.load("KR")
        assert ("ex_old" in b["promoted"]) is (not better)
        assert ("ex_w" in b["promoted"]) is better


def test_twins_take_one_slot(data_dir):
    keys = _keys(30)
    body = ex._empty("KR")
    a = _combo(keys, 22, 0.002, 0.004, 0.05)
    a["row"] = {d: 0.01 * ((i * 7) % 5 - 1) for i, d in enumerate(keys[:22])}
    body["combos"] = {"ex_a": a, "ex_b": {**json.loads(json.dumps(a)), "ov": {"scanner.min_rvol": 2.0, "risk.x": 1}}}
    ex.save("KR", body)
    ex.maintain("KR", {"mom_base": {d: 0.0 for d in keys}}, keys)
    assert len(ex.load("KR")["promoted"]) == 1


async def test_pool_is_computed_every_day_even_when_the_daily_quota_is_used(data_dir, monkeypatch):
    keys = _keys(30)
    base = [0.001 if i % 2 else 0.0 for i in range(30)]
    (data_dir / "wf_matrix_kr.json").write_text(json.dumps({"market": "KR", "v": at.MATRIX_VERSION, "penalty": 0, "settled": True,
                                                            "matrix": {"mom_base": dict(zip(keys, base))}, "detail": {}}))
    body = ex._empty("KR")
    body["mv"] = at.mver("KR")
    c = _combo(keys, 27, 0.002, 0.0, 0.05)
    c["frow"], c["ftr"] = {}, {}
    body["combos"] = {"ex_w": c}
    ex.save("KR", body)
    monkeypatch.setattr(ex, "done_today", lambda *a, **k: ex.DAY_MAX)
    asked = []

    def rep(market, ov, ds, days, busy=None, on_wait=None, lane=""):
        asked.append([d.isoformat() for d in days])
        return {d.isoformat(): {"ret": 0.003, "trades": 2} for d in days}

    class DS:
        def days(self):
            return [date.fromisoformat(k) for k in keys]

    async def build(n):
        return DS()
    assert ex.wants("KR")
    await ex.session(at.AutoTuner(cs.Settings(), dataset_builder=build), lambda: False, replay=rep)
    assert asked == [keys[27:]]                                                      # 안 본 사흘만
    w = ex.load("KR")["combos"]["ex_w"]
    assert sorted(w["frow"]) == keys[27:] and w["fwd"]["n"] == 3 and not w["fwd"]["ok"]   # 5일이 안 됐으니 아직 통과 아님


def test_records_pushed_out_are_not_tested_again_and_version_change_keeps_what_passed(data_dir, monkeypatch):
    keys = _keys(30)
    monkeypatch.setattr(ex, "KEEP", 3)
    body = ex._empty("KR")
    body["anchor"] = "mom_base"
    import time
    now = int(time.time())
    for i in range(5):
        body["combos"][f"ex_{i}"] = {"ov": {"n": i}, "label": str(i), "st": "r10", "t": now - 100 + i, "row": {}, "tr": {}}
    ex.save("KR", body)
    b = ex.load("KR")
    assert sorted(b["combos"]) == ["ex_2", "ex_3", "ex_4"] and sorted(b["seen"]) == ["ex_0", "ex_1"]
    old = ex._empty("KR")
    old["promoted"] = {"ex_p": {"ov": {"scanner.min_rvol": 2.0}, "label": "올린 것", "since": keys[20], "at": 1, "gap": 0.1}}
    old["combos"] = {"ex_w": _combo(keys, 22, 0.002, 0.004, 0.05), "ex_same": _combo(keys, 22, 0.002, 0.004, 0.04),
                     "ex_bad": {"ov": {}, "st": "r10", "row": {keys[0]: 0.0}, "t": 1}}
    n = ex._carry("KR", old)
    assert n["promoted"]["ex_p"]["since"] == keys[20]                                # 처음 보는 날짜의 시작은 그대로
    assert [r["last"] for r in n["retest"]] == [keys[21]]                             # 매매가 똑같던 둘은 하나만 다시 확인
    assert list(n["combos"]) == ["ex_p"]


def test_retest_judges_only_on_days_used_to_pick(monkeypatch):
    keys = _keys(30)
    monkeypatch.setattr(ex, "insample", lambda row, base, ks: {"sum": sum(row[d] for d in ks), "base": 0.0, "conf": 1.0, "sc": 1.0,
                                                               "ok": sum(row[d] for d in ks) > 0})
    for past, st in ((0.01, "wait"), (-0.01, "done")):                               # 그 뒤 날이 아무리 좋아도 과거로만 통과를 정한다
        body = {"retest": [{"ov": {}, "last": keys[21]}]}
        c = {"row": {d: (past if i < 22 else 0.05) for i, d in enumerate(keys)}, "tr": {d: 1 for d in keys}}
        ex._judge_retest(body, c, {}, keys)
        assert c["st"] == st and sorted(c["frow"]) == keys[22:] and len(c["row"]) == 22 and body["retest"] == []


# ------------------------------------------------------------------------------------------- 가상 vs 리플레이
class _DB:
    def __init__(self, trades):
        self.kv, self.tr = {}, trades

    def kv_get(self, k, d=None, shared=False):
        return self.kv.get(k, d)

    def kv_set(self, k, v, shared=False):
        self.kv[k] = json.loads(json.dumps(v))

    def trades_for_day(self, day):
        return [{"net": n} for n in self.tr.get(day, [])]


def test_shadow_compare_uses_only_whole_days_and_each_day_once(data_dir):
    db = _DB({"2026-12-30": [30_000, -10_000], "2026-12-31": [5_000], "2027-01-04": []})
    sc.note_session(db, "2026-12-30", "mom_base", 10_000_000)
    sc.note_session(db, "2026-12-30", "mom_base", 10_000_000, end=True)
    sc.note_session(db, "2026-12-31", "mom_base", 10_000_000, late=True)            # 점심에 켬 → 비교하지 않음
    sc.note_session(db, "2026-12-31", "mom_base", 10_000_000, end=True)
    sc.note_session(db, "2027-01-04", "rvol2", 10_000_000)                           # 장 중에 끔
    sc.note_session(db, "2027-01-05", "rvol2", 10_000_000, end=True)                 # 마감 뒤에 켬
    body = {"matrix": {"mom_base": {"2026-12-30": 0.001, "2026-12-31": 0.0}, "rvol2": {"2027-01-04": 0.0, "2027-01-05": 0.0}},
            "detail": {"mom_base": {"2026-12-30": {"trades": 1}}}}
    e = SimpleNamespace(db=db)
    new = sc.update("KR", {"paper": e, "cand": None}, body)
    assert [(r["day"], r["act"], r["n"], r["rep"], r["rn"]) for r in new] == [("2026-12-30", 0.002, 2, 0.001, 1)]
    assert sc.update("KR", {"paper": e}, body) == []
    assert "가상 +0.20% (2회) · 같은 날 리플레이 +0.10% (1회)" in sc.line(new[0], sc.summary(sc.load("KR")))


def test_verdict_and_stage_gate():
    from execution.paper_stage import STAGES, gate
    rows = [{"day": f"2027-01-{i + 1:02d}", "who": "paper", "act": 0.003, "rep": -0.001} for i in range(12)]
    s = sc.summary(rows)
    assert s["verdict"].endswith("후함") and sc.summary(rows[:3])["verdict"] == "기록 부족"
    r = {"stage": STAGES[2], "days": 20}
    held = gate(r, s)
    assert held["stage"] == STAGES[1] and "보류" in held["hold"]                      # 리플레이가 마이너스면 '안정'이라고 알리지 않는다
    assert gate(r, sc.summary([{**x, "rep": 0.002} for x in rows]))["stage"] == STAGES[2]
    assert gate(r, sc.summary(rows[:5]))["stage"] == STAGES[2] and gate(r, None) is r


def test_old_model_comparisons_are_ignored(data_dir):
    sc.path_for("KR").write_text(json.dumps({"v": sc.FILL_MODEL - 1, "rows": [{"day": "2026-12-24", "who": "paper", "act": 1, "rep": 0}]}))
    assert sc.load("KR") == []


# ------------------------------------------------------------------------------------------- 계산 방식이 바뀌었을 때
async def test_recompute_keeps_the_whole_period_even_when_interrupted(data_dir, monkeypatch):
    """12-29: 계산 방식이 바뀌면 최근 30일부터 다시 쌓아 비교 기간이 57일 → 32일로 줄던 문제."""
    keys = _keys(70, start=date.today() - timedelta(days=97))
    keys = [k for k in keys if k <= date.today().isoformat()]
    old = keys[-45:]
    (data_dir / "wf_matrix_kr.json").write_text(json.dumps({"market": "KR", "v": "옛것", "penalty": 0, "settled": True, "matrix": {
        "mom_base": {d: 0.0 for d in old}}, "detail": {}}), encoding="utf-8")
    asked, n_calls, stop_at = [], [0], [2]

    class Quit(Exception):
        pass

    def rep(market, ov, ds, days, **kw):
        n_calls[0] += 1
        if n_calls[0] == stop_at[0]:
            raise Quit                                                      # 첫 8일만 계산하고 꺼짐
        return {d.isoformat(): {"ret": 0.001, "trades": 1, "slip": None} for d in days}

    class DS:
        def __init__(self, ks):
            self.ks = ks

        def days(self):
            return [date.fromisoformat(k) for k in self.ks]

    async def build(n, **kw):
        asked.append(n)
        return DS(keys[-n:])
    monkeypatch.setattr(at, "_replay_blocking", rep)
    monkeypatch.setattr(at, "candidates", lambda m, lane="": {"mom_base": {}, "mom_wide": {"scanner.change_max": 0.2}})

    def tuner():
        t = at.AutoTuner(cs.Settings())
        t._dataset = build
        monkeypatch.setattr(t, "session_done", lambda: True)
        monkeypatch.setattr(t, "_explore_wanted", lambda *a: False)
        return t
    with pytest.raises(Quit):
        await tuner().run()
    body = json.loads((data_dir / "wf_matrix_kr.json").read_text(encoding="utf-8"))
    assert body["from"] == old[0] and sorted(body["matrix"]["mom_base"]) == old[:8] and body["computing"]
    stop_at[0] = -1
    await tuner().run()                                                      # 다시 켜면 이어서
    body = json.loads((data_dir / "wf_matrix_kr.json").read_text(encoding="utf-8"))
    assert all(sorted(body["matrix"][k]) == old for k in ("mom_base", "mom_wide"))
    asked.clear()
    await tuner().run()
    assert asked == [3]                                                      # 다 찬 뒤에는 예전처럼 새 날짜만
    assert not list(data_dir.glob("*.tmp"))
