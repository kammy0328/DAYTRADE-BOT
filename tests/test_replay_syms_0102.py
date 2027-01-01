"""01-02 점검: 미국 12-30 페이퍼는 0회 거래했는데 같은 날 리플레이(mom_base)는 6회 거래 (+0.77%).
리플레이 결과에는 날짜별 수익률·거래 수만 남아 어떤 종목을 언제 샀는지 알 수 없어, 실제 감시 목록과 견줘 원인을 찾을 수 없었다.
→ 리플레이가 그날 산 종목과 시각을 짧게 남기고, 가상 vs 리플레이 비교 줄에도 싣는다 (계산 결과는 바뀌지 않는다)."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

import backtest.auto_tune as at
import backtest.walkforward as wf
import config.settings as cs
from backtest.market_replay import trade_syms
from execution import shadow_compare as sc


@pytest.fixture
def data_dir(tmp_path, monkeypatch):
    for mod in (at, wf, cs):
        monkeypatch.setattr(mod, "DATA_DIR", tmp_path)
    return tmp_path


def test_trade_syms_short_and_capped():
    tr = [{"symbol": f"S{i}", "entry_time": f"2026-12-30T09:{40 + i:02d}:05-05:00"} for i in range(12)]
    got = trade_syms(tr)
    assert got[:2] == ["S0@09:40", "S1@09:41"] and len(got) == trade_syms.__defaults__[0]
    assert trade_syms([{"symbol": "NET", "entry_time": None}]) == ["NET"]
    assert trade_syms([]) == []


class _Worker:
    def alive(self):
        return True

    def day(self, market, ov, lane, d):
        return {"day": d.isoformat(), "ret": 0.0077, "trades": 6, "slip": None, "syms": ["NET@09:36"]}


def test_worker_result_keeps_syms(monkeypatch):
    from datetime import date
    monkeypatch.setattr(at, "_hold", lambda *a, **k: None)
    out = at._replay_in_worker(_Worker(), "US", {}, [date(2026, 12, 30)], None, None, "", ds=None)
    assert out["2026-12-30"]["syms"] == ["NET@09:36"]


class _DB:
    def __init__(self):
        self.kv = {}

    def kv_get(self, k, default=None):
        return self.kv.get(k, default)

    def kv_set(self, k, v):
        self.kv[k] = v

    def trades_for_day(self, day):
        return []


def test_shadow_compare_row_carries_replay_syms(data_dir):
    db = _DB()
    sc.note_session(db, "2026-12-30", "mom_base", 10_000)
    sc.note_session(db, "2026-12-30", "mom_base", 10_000, end=True)
    body = {"matrix": {"mom_base": {"2026-12-30": 0.0077}},
            "detail": {"mom_base": {"2026-12-30": {"trades": 6, "syms": ["NET@09:36", "PLTR@09:48"]}}}}
    new = sc.update("US", {"paper": SimpleNamespace(db=db)}, body)
    assert new[0]["rs"] == ["NET@09:36", "PLTR@09:48"]
    assert "리플레이 매수 NET@09:36, PLTR@09:48" in sc.line(new[0], sc.summary(sc.load("US")))
    # 예전 표(종목 기록 없음)는 예전처럼
    body["detail"]["mom_base"]["2026-12-30"].pop("syms")
    r = {**new[0]}
    r.pop("rs")
    assert "리플레이 매수" not in sc.line(r, sc.summary([r]))
