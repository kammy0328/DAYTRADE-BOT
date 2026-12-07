"""자동 판단(후보 전략 비교 → 다음 거래일 전략 선택)과 사용자 조작(킬스위치·포지션 종료)."""
import json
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


def _days(n):
    return [date(2026, 11, d) for d in range(2, 2 + n)]


class FakeDS:
    def __init__(self, days):
        self._d = days

    def days(self):
        return self._d


async def test_tuner_picks_best_recent_and_live_settings_match_backtest(data_dir, monkeypatch):
    calls = []

    def fake_replay(market, ov, ds, days):
        calls.append((ov.get("strategy.trading_windows"), tuple(days)))
        good = ov.get("strategy.trading_windows") is not None          # pb_morning 만 꾸준히 +
        return {d.isoformat(): (0.004 + 0.001 * (d.day % 2)) if good else -0.002 for d in days}

    monkeypatch.setattr(at, "_replay_blocking", fake_replay)

    async def build(n):
        return FakeDS(_days(12)[-n:])
    t = at.AutoTuner(cs.Settings(), dataset_builder=build)
    res = await t.run()
    assert res["pick"] == "pb_morning" and res["trade"]
    body = json.loads((data_dir / "active_params_kr.json").read_text(encoding="utf-8"))
    assert body["pick"] == "pb_morning"
    # 실매매 설정도 백테스트와 같은 순서(프리셋 → 후보 값)로 적용돼 오전 시간창이 살아 있어야 한다
    s = cs.load_settings("paper", market="KR")
    assert s.strategy.name == "pullback" and s.strategy.trading_windows == [["09:05", "10:15"]]
    assert s.wf_pick == "pb_morning"

    # 다음 날: 이미 계산한 날짜는 다시 돌리지 않는다
    n_before = len(calls)

    async def build2(n):
        return FakeDS(_days(13)[-n:])
    t2 = at.AutoTuner(cs.Settings(), dataset_builder=build2)
    await t2.run()
    new = calls[n_before:]
    assert new and all(days == (date(2026, 11, 14),) for _, days in new)


async def test_tuner_goes_flat_when_everything_loses(data_dir, monkeypatch):
    monkeypatch.setattr(at, "_replay_blocking", lambda m, ov, ds, days: {d.isoformat(): -0.001 for d in days})

    async def build(n):
        return FakeDS(_days(12)[-n:])
    res = await at.AutoTuner(cs.Settings(), dataset_builder=build).run()
    assert res["pick"] is None and not res["trade"]
    s = cs.load_settings("paper", market="KR")
    assert s.wf_trade is False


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
