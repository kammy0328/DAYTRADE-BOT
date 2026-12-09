"""운용 금액 모두 자동 (12-09): 단타는 주문가능 전액, 동전주 직접 금액 해제, 장기 모으기 하루 금액 자동."""
from types import SimpleNamespace

import main as M


class KV:
    def __init__(self):
        self.d = {}

    def kv_set(self, k, v):
        self.d[k] = v

    def kv_get(self, k, default=None):
        return self.d.get(k, default)


def _eng(ok=True):
    e = SimpleNamespace(s=SimpleNamespace(risk=SimpleNamespace(capital_max=False)), calls=[])

    def set_capital(a):
        e.calls.append(a)
        if ok:
            e.s.risk.capital_max = True
        return {"ok": ok, "msg": ""}
    e.set_capital = set_capital
    return e


def test_auto_all_sets_everything(monkeypatch, tmp_path):
    from execution.saver import Saver
    r = object.__new__(M.Runner)
    kr, us = _eng(), _eng()
    kr.saver = Saver(KV())
    pk = SimpleNamespace(db=KV())
    pk.db.kv_set("lane_manual_capital", True)
    r.engines = {"KR": kr, "US": us}
    r.penny = SimpleNamespace(engines={"KR": pk})
    r.assets = SimpleNamespace(now_view={"total": 7_160_000})
    r.advisor = SimpleNamespace(st={"last": {"targets": [{"bucket": "장기 모으기", "pct": 20}]}})
    res = r.auto_all()
    assert res["ok"] and kr.calls == ["max"] and us.calls == ["max"]
    assert pk.db.kv_get("lane_manual_capital") is False
    assert kr.saver.st["auto"] is True and kr.saver.st["amount"] == 24_000      # 716만원 × 20% ÷ 60거래일
    us2 = _eng(ok=False)
    r.engines = {"KR": kr, "US": us2}
    res = r.auto_all()
    assert not res["ok"] and "US" in res["msg"]                                 # 주문가능을 아직 모르면 다음에 다시
