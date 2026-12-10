"""12-09 '더 개선할 거 · 매매법 검증 · 경우의 수': 조합 탐색, 후보 수 운 보정(SPA), 장중에 굳은 '오늘' 칸,
60일까지 늘지 못하던 비교 기간, 돌파 전략에 안 먹던 매수 시간대, 새 청산(VWAP 이탈·최대 보유), 리플레이 임시 폴더."""
import asyncio
import json
import random
from datetime import date, datetime, timedelta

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
    ex._LAST.clear()
    ex._WANT.clear()
    return tmp_path


def _keys(n, start=date(2026, 10, 1)):
    out, d = [], start
    while len(out) < n:
        if d.weekday() < 5:
            out.append(d.isoformat())
        d += timedelta(days=1)
    return out


class FakeDS:
    def __init__(self, keys):
        self._d = [date.fromisoformat(k) for k in keys]

    def days(self):
        return list(self._d)


# ------------------------------------------------------------------------------------------- 탐색 공간
def test_canon_same_settings_same_key_and_defaults_dropped():
    k1, c1 = ex.canon("KR", {"scanner.min_rvol": 2.0, "strategy.mode": "breakout", "strategy.name": "momentum_breakout"})
    k2, c2 = ex.canon("KR", {"scanner.min_rvol": 2.0})
    assert k1 == k2 and c1 == c2 == {"scanner.min_rvol": 2.0}
    k3, _ = ex.canon("KR", {"scanner.min_rvol": 3.0})            # 국내 기본값과 같음 → 기본과 같은 조합
    assert k3 == ex.canon("KR", {})[0]
    # 눌림 재돌파는 그 기본값(단계별 청산)과 비교
    _k, c = ex.canon("KR", {"strategy.name": "pullback", "risk.exit_mode": "staged"})
    assert c == {"strategy.name": "pullback"}


def test_describe_and_sweep_cover_every_relevant_value():
    assert ex.describe("KR", {"scanner.min_rvol": 2.0, "risk.exit_mode": "staged"}) == "거래량 2배 · 단계별 청산"
    assert ex.describe("KR", {}) == "기본과 같음"
    assert ex.describe("KR", {"strategy.name": "pullback"}) == "눌림 재돌파"
    sw = ex._sweep("KR", {"scanner.min_rvol": 2.0, "risk.exit_mode": "staged"})
    keys = {ex.canon("KR", c)[0] for c in sw}
    assert len(keys) == len(sw) >= 60                         # 값 하나씩 바꾼 조합이 모두 다름
    assert ex.canon("KR", {"scanner.min_rvol": 2.0, "risk.exit_mode": "staged"})[0] not in keys   # 자기 자신은 빼고
    labels = {ex.describe("KR", c) for c in sw}
    assert "거래량 2배 · 오전만 · 단계별 청산" in labels and "거래량 2배 · 단계별 청산 · VWAP 이탈 청산" in labels
    # 단계별 청산에서는 '목표·트레일링' 전용 값(목표 수익 등)을 바꾸지 않는다 (효과 없는 조합 낭비 방지)
    assert not any("목표 +" in lb for lb in labels)


def test_neighbors_move_one_value_one_step():
    ov = {"scanner.min_rvol": 2.0, "risk.exit_mode": "staged"}
    nbs = ex.neighbors("KR", ov)
    assert 4 <= len(nbs) <= ex.NB_MAX
    assert {"scanner.min_rvol": 1.5, "risk.exit_mode": "staged"} in nbs          # 바꾼 값부터
    assert {"scanner.min_rvol": 2.5, "risk.exit_mode": "staged"} in nbs
    for c in nbs:
        diff = {k for k in set(c) | set(ov) if c.get(k) != ov.get(k)}
        assert len(diff) == 1


def test_random_and_mutations_are_valid_settings():
    rng = random.Random(3)
    for _ in range(60):
        c = ex._random_combo("KR", rng)
        s = ex._settings("KR", c)
        assert s.strategy.name in ("momentum_breakout", "pullback", "orb")
        m = ex._mutate("US", ex._random_combo("US", rng), rng)
        ex._settings("US", m)


# ------------------------------------------------------------------------------------------- 탐색 실행
def _main_matrix(tmp, keys, rows: dict):
    body = {"market": "KR", "v": at.MATRIX_VERSION, "penalty": 0, "settled": True,
            "matrix": {k: dict(zip(keys, v)) for k, v in rows.items()}, "detail": {}}
    (tmp / "wf_matrix_kr.json").write_text(json.dumps(body))


def _fake_replay(score):
    """설정마다 정해진 하루 수익 (score(ov, day) → 수익률). 리플레이 대신."""
    calls = []

    def rep(market, ov, ds, days, busy=None, on_wait=None, lane=""):
        out = {}
        for d in days:
            if busy is not None:
                busy()
            out[d.isoformat()] = {"ret": score(ov, d.isoformat()), "trades": 2}
        calls.append((dict(ov), [d.isoformat() for d in days]))
        return out
    return rep, calls


async def test_session_rejects_early_and_promotes_a_plateau(data_dir, monkeypatch):
    keys = _keys(30)
    base = [0.001 if i % 3 else -0.0005 for i in range(30)]
    _main_matrix(data_dir, keys, {"mom_base": base})
    monkeypatch.setattr(ex, "RUN_MAX", 400)

    def score(ov, d):
        i = keys.index(d)
        b = base[i]
        if ov.get("scanner.min_rvol") in (1.5, 2.0, 2.5):          # 거래량 기준을 낮추면 꾸준히 낫다 (평지)
            return b + 0.0012 + (0.0004 if i % 2 else 0.0)
        return b - 0.0003                                          # 나머지는 조금 못함 → 최근 10일에서 걸러짐

    rep, calls = _fake_replay(score)

    async def build(n):
        return FakeDS(keys)
    tuner = at.AutoTuner(cs.Settings(), dataset_builder=build)
    msg = await ex.session(tuner, lambda: False, replay=rep)
    body = ex.load("KR")
    sts = [c["st"] for c in body["combos"].values()]
    assert sts.count("r10") > 20                                     # 대부분 최근 10일만 돌리고 멈춤
    assert all(len(days) == 10 for ov, days in calls if ov.get("scanner.min_rvol") in (None, 3.0, 4.0)
               and len(days) <= 10)
    prom = body["promoted"]
    assert prom, msg
    k = next(iter(prom))
    assert body["combos"][k]["ov"].get("scanner.min_rvol") in (1.5, 2.0, 2.5)
    assert prom[k]["since"] == keys[-1]
    assert any("올림" in e["text"] for e in body["events"])
    # 본 성적표에 바로 들어가 내일부터는 새 날짜만 계산
    mat = json.loads((data_dir / "wf_matrix_kr.json").read_text())["matrix"]
    assert k in mat and len(mat[k]) == 30
    # 후보 목록에 들어가고 이름표가 붙는다
    assert k in wf.candidates("KR") and at.label(k).startswith("탐색: 거래량")


async def test_session_stops_without_saving_half_done_combo(data_dir):
    keys = _keys(25)
    _main_matrix(data_dir, keys, {"mom_base": [0.001] * 25})
    n = {"days": 0}

    def stop():
        n["days"] += 1
        return n["days"] > 30                     # 첫 조합(25일)을 끝낸 뒤 두 번째 조합 계산 도중 장이 열림

    def rep(market, ov, ds, days, busy=None, on_wait=None, lane=""):
        out = {}
        for d in days:
            busy()
            out[d.isoformat()] = {"ret": 0.002, "trades": 1}
        return out

    async def build(n_):
        return FakeDS(keys)
    tuner = at.AutoTuner(cs.Settings(), dataset_builder=build)
    await ex.session(tuner, stop, replay=rep)
    body = ex.load("KR")
    assert len(body["combos"]) == 1                                  # 중간에 멈춘 조합은 버림
    assert not at.heavy_lock().locked()


async def test_session_yields_to_waiting_main_run(data_dir):
    keys = _keys(25)
    _main_matrix(data_dir, keys, {"mom_base": [0.001] * 25})
    rep, calls = _fake_replay(lambda ov, d: 0.0)

    async def build(n):
        return FakeDS(keys)
    at._PENDING.add("us")
    try:
        await ex.session(at.AutoTuner(cs.Settings(), dataset_builder=build), lambda: False, replay=rep)
    finally:
        at._PENDING.discard("us")
    assert not calls                                                  # 본 계산이 기다리면 시작하지 않음


async def test_session_waits_for_enough_history(data_dir):
    keys = _keys(12)
    _main_matrix(data_dir, keys, {"mom_base": [0.001] * 12})
    rep, calls = _fake_replay(lambda ov, d: 0.0)
    msg = await ex.session(at.AutoTuner(cs.Settings()), lambda: False, replay=rep)
    assert not calls and "20거래일" in msg


def test_forward_check_gates_promoted_combo(data_dir, monkeypatch):
    """탐색에서 찾은 조합은 전체 기간이 좋아도, 올린 뒤 새 날짜 5일 이상에서 기본 이상이어야 고른다."""
    keys = _keys(40)
    k = "ex_deadbeef"
    body = ex._empty("KR")
    body["mv"] = at.MATRIX_VERSION
    body["promoted"] = {k: {"ov": {"scanner.min_rvol": 2.0}, "label": "거래량 2배", "since": keys[36]}}
    ex.save("KR", body)
    ex._PEEK.clear()
    base = [0.001] * 40
    good = [0.003] * 40
    mat = {"mom_base": dict(zip(keys, base)), k: dict(zip(keys, good))}
    monkeypatch.setattr(at, "spa_pvalue", lambda *a, **kw: 0.01)
    t = at.AutoTuner(cs.Settings())
    assert t.decide(mat)["pick"] == "mom_base"                 # 올린 뒤 3일뿐 → 아직 못 고름
    keys2 = keys + _keys(3, start=date.fromisoformat(keys[-1]) + timedelta(days=1))
    mat = {"mom_base": dict(zip(keys2, [0.001] * 43)), k: dict(zip(keys2, [0.003] * 43))}
    ex._PEEK.clear()
    assert t.decide(mat)["pick"] == k                          # 새 날짜 6일에서도 기본 이상 → 고름
    b = ex.load("KR")
    assert b["promoted"][k]["fwd"]["ok"] and any("앞으로 검증 통과" in e["text"] for e in b["events"])


def test_forward_failure_demotes_after_20_days(data_dir):
    keys = _keys(50)
    k = "ex_cafebabe"
    body = ex._empty("KR")
    body["promoted"] = {k: {"ov": {"scanner.min_rvol": 2.0}, "label": "거래량 2배", "since": keys[25]}}
    body["combos"] = {k: {"ov": {"scanner.min_rvol": 2.0}, "label": "거래량 2배", "st": "promoted", "t": 0}}
    ex.save("KR", body)
    ex._PEEK.clear()
    mat = {"mom_base": {d: 0.002 for d in keys}, k: {d: 0.0 for d in keys}}
    msgs = ex.maintain("KR", mat, keys)
    assert msgs and "내림" in msgs[0]
    b = ex.load("KR")
    assert k not in b["promoted"] and b["combos"][k]["st"] == "fwdfail"


def test_view_summarises_counts_and_sensitivity(data_dir):
    body = ex._empty("KR")
    keys = _keys(12)
    body["anchor"] = "rvol2"
    body["anchor_row"] = {d: 0.001 for d in keys}
    body["combos"] = {
        "ex_1": {"ov": {}, "label": "A", "st": "r10", "src": "sweep:rvol2", "anchor": "rvol2", "t": 0,
                 "row": {d: 0.0 for d in keys[-10:]}},
        "ex_2": {"ov": {}, "label": "B", "st": "done", "src": "random", "t": 0, "row": {d: 0.002 for d in keys}, "gap": 0.01},
    }
    ex.save("KR", body)
    v = ex.view("KR")
    assert v["n"] == 2 and v["rejected10"] == 1 and v["top"][0]["label"] == "B"
    assert v["sens"] and v["sens"][0]["label"] == "A" and v["sens"][0]["d10"] == pytest.approx(-0.01)


# ------------------------------------------------------------------------------------------- 운 보정 (SPA)
def test_spa_separates_real_edge_from_many_lucky_candidates():
    rng = random.Random(1)
    keys = _keys(40)
    base = [rng.gauss(0.001, 0.004) for _ in keys]
    mat = {"mom_base": dict(zip(keys, base))}
    for i in range(30):                                       # 기본보다 조금 못한 성적에 잡음만 더한 후보 30개
        mat[f"n{i}"] = {d: b - 0.0005 + rng.gauss(0, 0.002) for d, b in zip(keys, base)}
    p_noise = at.spa_pvalue(mat, keys, B=400)
    mat["real"] = {d: b + 0.002 + rng.gauss(0, 0.001) for d, b in zip(keys, base)}   # 하루 +0.2%p 진짜 우위
    p_real = at.spa_pvalue(mat, keys, B=400)
    assert p_noise > 0.2 and p_real < 0.05


def test_decide_keeps_default_when_best_is_probably_luck(data_dir, monkeypatch):
    keys = _keys(30)
    mat = {"mom_base": {d: 0.001 for d in keys}, "rvol2": {d: 0.0015 + (0.0005 if i % 2 else 0) for i, d in enumerate(keys)}}
    monkeypatch.setattr(at, "spa_pvalue", lambda *a, **kw: 0.35)
    res = at.AutoTuner(cs.Settings()).decide(mat)
    assert res["pick"] == "mom_base" and "우연일 확률 35%" in res["why"]
    monkeypatch.setattr(at, "spa_pvalue", lambda *a, **kw: 0.05)
    res = at.AutoTuner(cs.Settings()).decide(mat)
    assert res["pick"] == "rvol2" and "운 보정 우연 확률 5%" in res["why"]


# ------------------------------------------------------------------------------------------- 성적표 칸
async def _run_with(data_dir, monkeypatch, keys, ds_keys, done, settled):
    body = {"market": "KR", "v": at.MATRIX_VERSION, "penalty": 0, "matrix": {"mom_base": {d: 0.0 for d in keys}}, "detail": {}}
    if settled:
        body["settled"] = True
    (data_dir / "wf_matrix_kr.json").write_text(json.dumps(body))
    monkeypatch.setattr(at, "_replay_blocking", lambda market, ov, ds, days, **kw: {d.isoformat(): 0.001 for d in days})
    monkeypatch.setattr(at, "candidates", lambda m, lane="": {"mom_base": {}})
    got = {}

    async def build(n, **kw):
        got["include_today"] = kw.get("include_today")
        return FakeDS(ds_keys)
    t = at.AutoTuner(cs.Settings())
    t._dataset = build
    monkeypatch.setattr(t, "session_done", lambda: done)
    await t.run()
    return got, json.loads((data_dir / "wf_matrix_kr.json").read_text())


async def test_today_not_computed_before_close(data_dir, monkeypatch):
    """12-09: 08:47 에 이어서 계산하다 09:06 에 '오늘'을 0건으로 계산해 굳었다 → 장이 끝나기 전엔 오늘 칸을 지우고 안 넣는다."""
    today = datetime.now(cs.Settings().profile.tz).date()
    keys = [k for k in _keys(40, start=today - timedelta(days=60)) if k < today.isoformat()][-22:] + [today.isoformat()]
    got, saved = await _run_with(data_dir, monkeypatch, keys, keys[:-1], done=False, settled=True)
    assert got["include_today"] is False
    assert today.isoformat() not in saved["matrix"]["mom_base"]
    assert saved["matrix"]["mom_base"][keys[-2]] == 0.0                    # 끝난 날은 그대로


async def test_old_unsettled_last_day_is_recomputed_once(data_dir, monkeypatch):
    """예전 버전 표(settled 없음)의 마지막 날은 장중에 계산됐을 수 있어 한 번 다시 계산한다."""
    keys = _keys(23)
    got, saved = await _run_with(data_dir, monkeypatch, keys, keys, done=True, settled=False)
    row = saved["matrix"]["mom_base"]
    assert row[keys[-1]] == 0.001 and row[keys[-2]] == 0.0 and saved["settled"] is True
    got, saved = await _run_with(data_dir, monkeypatch, keys, keys, done=True, settled=True)
    assert saved["matrix"]["mom_base"][keys[-1]] == 0.0                    # 확정 표는 다시 안 돌림


def test_window_grows_to_60_days(data_dir):
    t = at.AutoTuner(cs.Settings())
    keys = _keys(61)
    t.save({"mom_base": {d: 0.0 for d in keys}})
    assert len(json.loads(t.path.read_text())["matrix"]["mom_base"]) == 61        # 예전엔 40일에서 잘림


# ------------------------------------------------------------------------------------------- 엔진·청산
def _engine(strategy="momentum_breakout", windows=None):
    from types import SimpleNamespace
    from core.clock import KST
    import engine as eng_mod
    e = eng_mod.Engine.__new__(eng_mod.Engine)
    s = cs.Settings()
    s.strategy.name = strategy
    s.strategy.trading_windows = windows or []
    e.s, e.tz = s, KST
    e.clock = SimpleNamespace(now=lambda: datetime(2026, 12, 9, 10, 30, tzinfo=KST))
    return e


def test_trading_windows_apply_to_breakout_strategy():
    assert _engine(windows=[["09:05", "10:15"]])._outside_windows()          # 10:30 은 오전 1시간 밖
    assert not _engine(windows=[["09:05", "11:30"]])._outside_windows()
    assert not _engine()._outside_windows()                                   # 비우면 제한 없음
    assert not _engine("pullback", [["09:05", "10:15"]])._outside_windows()   # 눌림 재돌파는 전략 안에서 봄


def test_max_hold_exit_and_vwap_setting_defaults_off():
    from core.models import ExitReason, Position
    from execution.portfolio import Portfolio
    from execution.risk_manager import RiskManager
    from core.clock import KST
    s = cs.Settings()
    assert s.risk.max_hold_min == 0 and s.risk.exit_below_vwap is False
    s.risk.max_hold_min = 20
    t0 = datetime(2026, 12, 9, 10, 0, tzinfo=KST)
    pf = Portfolio(s)
    rm = RiskManager(s, pf, None)
    p = Position("005930", "삼성전자", 10, 10_000.0, t0, initial_stop=9_900.0, stop_price=9_900.0, peak_price=10_000.0)
    assert rm.evaluate(p, 10_050.0, t0 + timedelta(minutes=19)) is None
    sig = rm.evaluate(p, 10_050.0, t0 + timedelta(minutes=20))
    assert sig is not None and sig.reason == ExitReason.TIME_CUT and "최대 보유 20분" in sig.note


def test_replay_removes_its_temp_folder(tmp_path, monkeypatch):
    import tempfile
    from backtest import market_replay as mr
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    from tests.test_market_replay import D, _ds

    def fac():
        s = cs.Settings()
        s.mode = "paper"
        s.risk.catastrophe_stop = False
        s.scanner.min_trading_amount = 0
        s.scanner.min_rvol = 0
        return s
    asyncio.run(mr.run_replay(fac, _ds(), [D], progress=lambda *_: None))
    assert not list(tmp_path.glob("replay_*"))
    old = tmp_path / "replay_old"
    old.mkdir()
    import os
    import time
    os.utime(old, (time.time() - 7 * 3600, time.time() - 7 * 3600))
    assert mr.cleanup_temp() == 1 and not old.exists()


async def test_session_cancelled_while_waiting_for_lock_does_not_break_lock(data_dir):
    keys = _keys(25)
    _main_matrix(data_dir, keys, {"mom_base": [0.001] * 25})
    rep, calls = _fake_replay(lambda ov, d: 0.0)

    async def build(n):
        return FakeDS(keys)
    lock = at.heavy_lock()
    await lock.acquire()                                   # 다른 시장 본 계산이 잡고 있음
    task = asyncio.create_task(ex.session(at.AutoTuner(cs.Settings(), dataset_builder=build), lambda: False, replay=rep))
    await asyncio.sleep(0.01)
    task.cancel()                                          # 기다리는 중에 장 시작 → 취소
    with pytest.raises(asyncio.CancelledError):
        await task
    assert lock.locked()                                   # 남의 잠금을 풀지 않음
    lock.release()
    assert not calls


def test_engine_explore_stop_conditions():
    from types import SimpleNamespace
    import engine as eng_mod
    from core.clock import KST
    from core.clock import Phase
    e = eng_mod.Engine.__new__(eng_mod.Engine)
    e.s = cs.Settings()
    e._stopping, e._tune_wait, e.phase = False, "", Phase.AFTER
    e.day = date(2026, 12, 9)
    e._tuned_day = "2026-12-09"
    e._is_busy = lambda: False
    e._is_market_hours = lambda: False
    e.others_busy = lambda: False
    e._active_stale = lambda: False
    assert not e._explore_stop()
    e._tune_wait = "AI 후보 검증"
    assert e._explore_stop()                               # 본 계산(AI 후보 검증)이 먼저
    e._tune_wait = ""
    e._tuned_day = "2026-12-08"
    assert e._explore_stop()                               # 오늘 장 마감 뒤 계산이 아직
    e._tuned_day = "2026-12-09"
    e.others_busy = lambda: True
    assert e._explore_stop()                               # 다른 시장 장중
    e.others_busy = lambda: False
    e.s.explore = False
    assert e._explore_stop()                               # 사용자가 끔


def test_needs_today_after_close_only(data_dir, monkeypatch):
    t = at.AutoTuner(cs.Settings())
    today = datetime.now(cs.Settings().profile.tz).date()
    prev = (today - timedelta(days=1)).isoformat()
    t.save({"mom_base": {prev: 0.0}})
    monkeypatch.setattr(t, "session_done", lambda: False)
    assert not t.needs_today()                                  # 장 끝나기 전엔 채우지 않음
    monkeypatch.setattr(t, "session_done", lambda: True)
    assert t.needs_today() == (today.weekday() < 5)             # 평일 마감 뒤 오늘 칸이 없으면 채움
    t.save({"mom_base": {prev: 0.0, today.isoformat(): 0.001}})
    assert not t.needs_today()


def test_rate_limiter_slows_group_after_429_and_recovers(monkeypatch):
    import broker.rate_limiter as rl
    t = {"now": 1000.0}
    monkeypatch.setattr(rl.time, "monotonic", lambda: t["now"])
    lim = rl.RateLimiter({"MARKET_DATA": 10.0}, safety=1.0)
    assert lim._rate_for("MARKET_DATA") == 10.0
    lim.penalize("MARKET_DATA", 1.0)
    assert lim._rate_for("MARKET_DATA") == pytest.approx(8.5) and lim.hits429 == {"MARKET_DATA": 1}
    assert lim._bucket("MARKET_DATA:shadow").blocked_until >= 1003.0          # 페이퍼 몫이 더 오래 쉼
    for _ in range(10):
        lim.penalize("MARKET_DATA", 1.0)
    assert lim._rate_for("MARKET_DATA") == pytest.approx(4.0)                  # 최저 40%
    t["now"] += 61 + 60 * 12
    assert lim._rate_for("MARKET_DATA") == pytest.approx(10.0)                 # 조용해지면 되돌아옴


def test_replay_top_limits_ranking_and_series_are_shared():
    from tests.test_market_replay import D, _ds
    from backtest.market_replay import ReplayMarket
    from types import SimpleNamespace
    ds = _ds()
    a = ReplayMarket(ds, SimpleNamespace(tz=None, now=lambda: None))
    b = ReplayMarket(ds, SimpleNamespace(tz=None, now=lambda: None))
    assert a.series is b.series                                               # 한 번만 만듦
    uni = ds.universe[D]
    a.day = D
    a.top = 1
    a._cut = lambda: datetime.combine(D, datetime.max.time()).replace(tzinfo=ds.bars[uni[0]][0]["t"].tzinfo)
    got = asyncio.run(a.get_rankings())
    assert {r.symbol for r in got} <= set(uni[:1])


async def test_main_run_saves_in_chunks(data_dir, monkeypatch):
    keys = _keys(20)
    calls = []

    def rep(market, ov, ds, days, **kw):
        calls.append(len(days))
        return {d.isoformat(): 0.001 for d in days}
    monkeypatch.setattr(at, "_replay_blocking", rep)
    monkeypatch.setattr(at, "candidates", lambda m, lane="": {"mom_base": {}})

    async def build(n, **kw):
        return FakeDS(keys)
    t = at.AutoTuner(cs.Settings())
    t._dataset = build
    monkeypatch.setattr(t, "session_done", lambda: True)
    await t.run()
    assert calls == [8, 8, 4]


async def test_progress_eta_and_queue(data_dir, monkeypatch):
    keys = _keys(20)
    seen = []

    def rep(market, ov, ds, days, **kw):
        seen.append((dict(at._HOLDER), at.queue_view()))
        return {d.isoformat(): 0.001 for d in days}
    monkeypatch.setattr(at, "_replay_blocking", rep)
    monkeypatch.setattr(at, "candidates", lambda m, lane="": {"mom_base": {}, "rvol2": {"scanner.min_rvol": 2.0}})

    async def build(n, **kw):
        return FakeDS(keys)
    t = at.AutoTuner(cs.Settings())
    t._dataset = build
    monkeypatch.setattr(t, "session_done", lambda: True)
    await t.run()
    assert seen[0][1]["now"] == "국내 자동 판단"
    assert not at._HOLDER["key"] and t.progress == {}               # 끝나면 비움
    assert at.eta_text(5400) == "약 1시간 30분" and at.eta_text(300) == "약 5분"


async def test_penny_collect_only_for_lanes_after_close(data_dir, monkeypatch):
    s = cs.Settings()
    t = at.AutoTuner(s)
    assert await t.collect_today() == 0                               # 동전주가 아니면 안 함
    t.lane = "penny"
    got = {}

    async def build(n, **kw):
        got.update(n=n, **kw)
        from types import SimpleNamespace
        return SimpleNamespace(bars={"A": [], "B": []})
    t._dataset = build
    monkeypatch.setattr(t, "session_done", lambda: False)
    assert await t.collect_today() == 2 and got == {"n": 2, "include_today": False}   # 장 전: 지난 2거래일 (12-09 저녁 변경)
    monkeypatch.setattr(t, "session_done", lambda: True)
    assert await t.collect_today() == 2 and got == {"n": 2, "include_today": True}


async def test_window_does_not_grow_backwards_on_restart(data_dir, monkeypatch):
    """시세 묶음이 여유로 더 받은 오래된 날은 계산하지 않는다 (재시작마다 비교 기간이 뒤로 늘던 문제)."""
    keys = _keys(30)
    body = {"market": "KR", "v": at.MATRIX_VERSION, "penalty": 0, "settled": True,
            "matrix": {"mom_base": {d: 0.0 for d in keys[2:]}}, "detail": {}}      # 기존 표: 28일
    (data_dir / "wf_matrix_kr.json").write_text(json.dumps(body))
    seen = []

    def rep(market, ov, ds, days, **kw):
        seen.extend(d.isoformat() for d in days)
        return {d.isoformat(): 0.001 for d in days}
    monkeypatch.setattr(at, "_replay_blocking", rep)
    monkeypatch.setattr(at, "candidates", lambda m, lane="": {"mom_base": {}, "new": {"scanner.min_rvol": 2.0}})

    async def build(n, **kw):
        return FakeDS(keys)                       # 새 후보 때문에 기간 + 2일을 받음
    t = at.AutoTuner(cs.Settings())
    t._dataset = build
    monkeypatch.setattr(t, "session_done", lambda: True)
    await t.run()
    saved = json.loads((data_dir / "wf_matrix_kr.json").read_text())["matrix"]
    assert keys[0] not in seen and keys[1] not in seen
    assert len(saved["new"]) == 28 and len(saved["mom_base"]) == 28


async def test_markets_take_turns_and_memory_after_loading_is_lenient(data_dir, monkeypatch):
    """12-09: 미국이 10분마다 잠금을 다시 잡아 국내 탐색이 한 번도 못 돌았다 · 국내는 묶음을 만들자마자 메모리 85% 를 넘겨 멈췄다."""
    import time as _t
    keys = _keys(30)
    _main_matrix(data_dir, keys, {"mom_base": [0.001] * 30})
    rep, calls = _fake_replay(lambda ov, d: 0.0005)

    async def build(n):
        return FakeDS(keys)
    ex._LAST.clear()
    ex._WANT.clear()
    ex._LAST["m"] = "KR"
    ex._WANT["US"] = _t.time()                                        # 미국이 기다리는 중
    msg = await ex.session(at.AutoTuner(cs.Settings(), dataset_builder=build), lambda: False, replay=rep)
    assert msg == "" and not calls                                    # 국내는 방금 했으니 이번엔 양보
    ex._WANT.clear()
    seen = []
    monkeypatch.setattr(ex, "mem_ok", lambda loaded=False: seen.append(loaded) or True)
    monkeypatch.setattr(ex, "RUN_MAX", 2)
    await ex.session(at.AutoTuner(cs.Settings(), dataset_builder=build), lambda: False, replay=rep)
    assert calls and False in seen and True in seen                   # 묶음 전엔 엄격, 뒤엔 너그럽게
    assert ex._LAST["m"] == "KR"


async def test_main_run_lends_full_dataset_to_explorer(data_dir, monkeypatch):
    """12-10: 조합 탐색이 메모리 85% 기준에 막혀 국내·미국 모두 0개였다 → 본 계산이 전체 기간 묶음을 받아
    다음 거래일 전략을 정한 뒤, 같은 묶음(잠금도 그대로)으로 탐색까지 이어서 한다. 엔진이 없으면(테스트·리플레이) 안 함."""
    keys = _keys(24)
    body = {"market": "KR", "v": at.MATRIX_VERSION, "penalty": 0, "settled": True,
            "matrix": {"mom_base": {d: 0.001 for d in keys[2:]}}, "detail": {}}
    (data_dir / "wf_matrix_kr.json").write_text(json.dumps(body))
    monkeypatch.setattr(at, "_replay_blocking", lambda m, ov, ds, days, **kw: {d.isoformat(): 0.001 for d in days})
    monkeypatch.setattr(at, "candidates", lambda m, lane="": {"mom_base": {}})
    asked, lent = [], []

    async def build(n, **kw):
        asked.append(n)
        return FakeDS(keys)

    async def sess(tuner, stop, replay=None, ds_ready=None):
        lent.append((ds_ready, at.heavy_lock().locked(), stop()))
        return "탐색 3개"
    monkeypatch.setattr(ex, "session", sess)
    t = at.AutoTuner(cs.Settings())
    t._dataset = build
    monkeypatch.setattr(t, "session_done", lambda: True)
    await t.run()
    assert asked == [3] and not lent                     # 엔진이 안 붙은 튜너: 평소처럼 3일만, 탐색 안 함
    t.explore_stop = lambda: False
    await t.run()
    assert asked[-1] == 24 and len(lent) == 1             # 전체 기간을 받고
    ds, locked, stopped = lent[0]
    assert isinstance(ds, FakeDS) and locked and not stopped
    assert not at.heavy_lock().locked()                   # 끝나면 잠금을 놓음
    t.explore_stop = lambda: True                         # 장 시작 등 → 탐색 안 하고 3일만
    await t.run()
    assert asked[-1] == 3 and len(lent) == 1


async def test_session_with_lent_dataset_skips_lock_and_build(data_dir, monkeypatch):
    keys = _keys(25)
    _main_matrix(data_dir, keys, {"mom_base": [0.001] * 25})
    monkeypatch.setattr(ex, "RUN_MAX", 3)
    rep, calls = _fake_replay(lambda ov, d: 0.0005)

    async def build(n):
        raise AssertionError("묶음을 새로 만들면 안 됨")
    tuner = at.AutoTuner(cs.Settings(), dataset_builder=build)
    await at.heavy_lock().acquire()                         # 본 계산이 잠금을 쥔 채로 빌려줌
    try:
        monkeypatch.setattr(ex, "mem_ok", lambda loaded=False: loaded == "ready")   # 빌린 묶음은 느슨한 기준
        msg = await ex.session(tuner, lambda: False, replay=rep, ds_ready=FakeDS(keys))
    finally:
        at.heavy_lock().release()
    assert calls and "3개" in msg
