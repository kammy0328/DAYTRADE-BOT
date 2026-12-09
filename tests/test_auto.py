"""자동 판단(후보 전략 비교 → 다음 거래일 전략 선택)과 사용자 조작(킬스위치·포지션 종료)."""
from datetime import date

import pytest

import backtest.auto_tune as at
import backtest.walkforward as wf
import config.settings as cs


@pytest.fixture
def data_dir(tmp_path, monkeypatch):
    for mod in (at, wf, cs):
        monkeypatch.setattr(mod, "DATA_DIR", tmp_path)
    return tmp_path


class FakeDS:
    def __init__(self, days):
        self._d = days

    def days(self):
        return self._d


def _days(n):
    from datetime import timedelta
    return [date(2026, 10, 1) + timedelta(days=i) for i in range(n)]


async def test_tuner_keeps_default_until_enough_evidence(data_dir, monkeypatch):
    monkeypatch.setattr(at, "_replay_blocking", lambda m, ov, ds, days: {
        d.isoformat(): 0.01 if ov.get("strategy.trading_windows") else 0.0 for d in days})

    async def build(n):
        return FakeDS(_days(10)[-n:])
    res = await at.AutoTuner(cs.Settings(), dataset_builder=build).run()
    assert res["pick"] == "mom_base" and res["trade"]           # 10일로는 바꾸지 않음


async def test_tuner_switches_only_on_clear_margin_and_live_matches_backtest(data_dir, monkeypatch):
    calls = []

    def fake_replay(market, ov, ds, days):
        calls.append(tuple(days))
        if ov.get("strategy.trading_windows"):
            return {d.isoformat(): 0.002 for d in days}           # 22일 +4.4%
        if not ov:
            return {d.isoformat(): 0.001 for d in days}           # 기본 +2.2% → 차이 2.2%p
        return {d.isoformat(): -0.001 for d in days}

    monkeypatch.setattr(at, "_replay_blocking", fake_replay)

    async def build(n):
        return FakeDS(_days(22)[-n:])
    res = await at.AutoTuner(cs.Settings(), dataset_builder=build).run()
    assert res["pick"] == "pb_morning" and res["trade"]
    s = cs.load_settings("paper", market="KR")
    assert s.strategy.name == "pullback" and s.strategy.trading_windows == [["09:05", "10:15"]]

    n_before = len(calls)                                          # 다음 날: 새 날짜만 계산

    async def build2(n):
        return FakeDS(_days(23)[-n:])
    await at.AutoTuner(cs.Settings(), dataset_builder=build2).run()
    assert calls[n_before:] and all(c == (_days(23)[-1],) for c in calls[n_before:])


async def test_tuner_stands_aside_only_when_default_is_broken(data_dir, monkeypatch):
    monkeypatch.setattr(at, "_replay_blocking", lambda m, ov, ds, days: {d.isoformat(): -0.002 for d in days})

    async def build(n):
        return FakeDS(_days(22)[-n:])
    res = await at.AutoTuner(cs.Settings(), dataset_builder=build).run()
    assert res["pick"] is None and not res["trade"]
    assert cs.load_settings("paper", market="KR").wf_trade is False


async def test_kill_switch_persists_and_close_all(settings, data_dir, tmp_path):
    from engine import Engine
    settings.mode = "demo"
    e = Engine(settings)
    assert (await e.command("halt"))["ok"]
    assert e.risk.entry_block("005930", None, False) == "정지됨 (사용자)"
    assert (await e.command("close_all"))["ok"]
    assert (await e.command("settings", {"risk.capital": 1}))["ok"] is False     # 설정 변경은 더 이상 없음
    e.db.close()
    e2 = Engine(settings)                         # 재시작해도 킬스위치 유지
    assert e2.risk.manual_pause is True
    await e2.command("unhalt")
    assert e2.risk.manual_pause is False
    e2.db.close()


def test_switch_needs_margin_and_both_halves(data_dir):
    days = [d.isoformat() for d in _days(22)]
    t = at.AutoTuner(cs.Settings(), dataset_builder=None)
    base = {d: 0.0005 for d in days}                                             # 기본 +1.1%
    # 합계는 +3.3% 로 훨씬 높지만 앞 절반에서는 기본보다 못함 (한 번의 큰 수익에 기댄 후보) → 유지
    lumpy = {d: (-0.001 if i < 11 else 0.004) for i, d in enumerate(days)}
    assert t.decide({"mom_base": base, "pb_default": lumpy})["pick"] == "mom_base"
    # 앞·뒤 모두 기본 이상이고 합계가 1%p 넘게 높음 → 교체
    steady = {d: 0.0011 for d in days}                                           # +2.4%
    assert t.decide({"mom_base": base, "pb_default": steady})["pick"] == "pb_default"
    # 꾸준하지만 차이가 1%p 미만 → 유지
    close = {d: 0.0008 for d in days}                                            # +1.8%
    assert t.decide({"mom_base": base, "pb_default": close})["pick"] == "mom_base"


def test_sanity_flags_all_zero_matrix():
    from backtest.auto_tune import AutoTuner
    days = [f"2026-11-{d:02d}" for d in range(10, 17)]
    mat = {"mom_base": {d: 0.0 for d in days}, "pb_default": {d: 0.0 for d in days}}
    zero = {k: {d: {"trades": 0} for d in days} for k in mat}
    assert "0건" in AutoTuner.sanity(zero, mat)
    ok = {**zero, "pb_default": {**zero["pb_default"], days[3]: {"trades": 2}}}
    assert AutoTuner.sanity(ok, mat) == ""
    assert AutoTuner.sanity(zero, {k: {d: 0.0 for d in days[:3]} for k in mat}) == ""   # 자료가 짧으면 판단 안 함


def test_decide_waits_when_pick_itself_is_not_reliable(data_dir):
    """고른 전략 자신의 이익도 우연일 수 있으면(신뢰도 80% 미만) 관망 — 실제 돈은 쉬고 가상·후보는 계속."""
    from backtest.auto_tune import DEFAULT, AutoTuner
    from config.settings import load_settings
    t = AutoTuner(load_settings("paper", market="US"))
    keys = [f"2026-11-{d:02d}" for d in range(1, 29)]
    noisy = [0.01 if i % 2 else -0.0098 for i in range(28)]        # 거의 0 근처에서 출렁
    res = t.decide({DEFAULT: dict(zip(keys, noisy))})
    assert res["trade"] is False and "관망" in res["why"]
    steady = [0.002 if i % 4 else -0.001 for i in range(28)]
    res = t.decide({DEFAULT: dict(zip(keys, steady))})
    assert res["trade"] is True and res["pick"] == DEFAULT


def test_switch_needs_recent_10_days_too(data_dir):
    """기간 조정: 전체·앞뒤 절반은 나아도 최근 10거래일에 기본보다 못하면 바꾸지 않는다."""
    from backtest.auto_tune import DEFAULT, AutoTuner
    from config.settings import load_settings
    t = AutoTuner(load_settings("paper", market="KR"))
    keys = [f"2026-11-{d:02d}" for d in range(1, 31)]
    base = [0.002] * 30
    faded = [0.006] * 20 + [0.001] * 10              # 전체 +13% (기본 +6%), 앞 절반·뒤 절반 모두 앞섬, 최근 10일만 뒤짐
    res = t.decide({DEFAULT: dict(zip(keys, base)), "rvol2": dict(zip(keys, faded))})
    assert res["pick"] == DEFAULT
    steady = [0.006] * 20 + [0.003] * 10
    res = t.decide({DEFAULT: dict(zip(keys, base)), "rvol2": dict(zip(keys, steady))})
    assert res["pick"] == "rvol2"
