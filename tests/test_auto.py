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
    assert e.risk.entry_block("005930", None, False) == "킬스위치 (사용자)"
    assert (await e.command("close_all"))["ok"]
    assert (await e.command("settings", {"risk.capital": 1}))["ok"] is False     # 설정 변경은 더 이상 없음
    e.db.close()
    e2 = Engine(settings)                         # 재시작해도 킬스위치 유지
    assert e2.risk.manual_pause is True
    await e2.command("unhalt")
    assert e2.risk.manual_pause is False
    e2.db.close()
