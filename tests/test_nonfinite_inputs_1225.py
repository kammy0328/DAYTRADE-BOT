"""12-25: 'nan' · 'inf' 글자는 float() 로 읽히고, nan 은 어떤 비교도 거짓이라 '범위 밖이면 거절' 식을 그냥 지나간다.
그대로 저장되면 화면이 받는 JSON 에 NaN 이 들어가 그 화면이 열리지 않고, 다시 켜도 남는다. 금액·기간 입력은 유한한 수만 받는다."""
import json
import math

import pytest

from execution.advisor import Advisor
from execution.allocation import Allocator as Allocation


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), -float("inf"), -1.0, 2e12])
def test_advisor_cash_rejects_non_finite(bad, tmp_path):
    a = Advisor.__new__(Advisor)
    a.st = {"cash": 5000.0, "cash_note": "", "at": 1.0}
    a._save = lambda: None
    r = a.set_cash(bad)
    assert r["ok"] is False and a.st["cash"] == 5000.0
    json.dumps(a.st, allow_nan=False)


def test_allocation_dismiss_uses_default_for_bad_days():
    import time
    al = Allocation.__new__(Allocation)
    al.state, al.items = {"dismissed": {}}, []
    al._save = lambda: None
    for bad in (float("nan"), float("inf"), -3, 0, 1e9, "7", None):
        al.dismiss("k", bad)
        until = al.state["dismissed"]["k"]
        assert math.isfinite(until) and 2.9 * 86400 < until - time.time() < 3.1 * 86400, bad
    al.dismiss("k", 7)
    assert 6.9 * 86400 < al.state["dismissed"]["k"] - time.time() < 7.1 * 86400


@pytest.mark.parametrize("bad", ["nan", "inf", "-inf", "0", "-5"])
async def test_engine_capital_rejects_non_finite(bad, settings, tmp_path, monkeypatch):
    from engine import Engine
    import config.settings as cs
    monkeypatch.setattr(cs, "ENV_PATH", tmp_path / ".env")
    settings.mode = "demo"
    e = Engine(settings)
    before = e.s.risk.capital
    r = e.set_capital(float(bad))
    assert r["ok"] is False and e.s.risk.capital == before and math.isfinite(e.s.risk.capital)
    assert not (tmp_path / ".env").exists()                    # 거절한 값으로 설정 파일을 건드리지 않는다


def test_ui_json_never_carries_nan(caplog):
    """화면 응답에 nan · inf 가 섞여도 브라우저가 읽을 수 있는 JSON 이 나가고, 어디에 있었는지 기록에 남는다."""
    import logging
    from core import repeat_log
    from ui.server import _dumps, _jr
    getattr(repeat_log, "_SEEN", {}).clear() if hasattr(repeat_log, "_SEEN") else None
    data = {"ok": True, "pnl": float("nan"), "rows": [{"px": 1.5, "chg": float("inf")}, {"px": float("-inf")}], "name": "제주항공"}
    with caplog.at_level(logging.WARNING, logger="ui"):
        text = _dumps(data)
    back = json.loads(text, parse_constant=lambda c: pytest.fail(f"JSON 에 {c} 가 있음"))
    assert back == {"ok": True, "pnl": None, "rows": [{"px": 1.5, "chg": None}, {"px": None}], "name": "제주항공"}
    assert "제주항공" in text                                            # 한글은 그대로
    assert any("pnl" in r.getMessage() and "rows[0].chg" in r.getMessage() for r in caplog.records)
    assert json.loads(_dumps({"a": 1.0, "b": [2, 3.5], "c": None})) == {"a": 1.0, "b": [2, 3.5], "c": None}
    body = _jr({"v": float("nan")}).text
    assert json.loads(body, parse_constant=lambda c: pytest.fail(c)) == {"v": None}
