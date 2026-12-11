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


def test_saver_amount_is_stable(monkeypatch):
    """12-11: 총자산이 경계에서 오르내려 5분마다 17,000↔18,000, 오늘 몫을 넣은 뒤 배분 목표가 바뀌자 17,000→5,000."""
    import datetime as dt
    from execution.saver import Saver
    r = object.__new__(M.Runner)
    kr = _eng()
    kr.saver = Saver(KV())
    kr.saver.st.update(auto=True, on=True, amount=17_000)
    r.engines = {"KR": kr}
    r.penny = None
    r.advisor = SimpleNamespace(st={"last": {"targets": [{"bucket": "장기 모으기", "pct": 15}]}})
    monkeypatch.setattr(M, "set_env_value", lambda *a, **k: None)
    monkeypatch.setattr("config.settings._env", lambda k, d=None, t=str: True)
    r.assets = SimpleNamespace(now_view={"total": 6_900_000})        # 6.9M × 15% / 60 = 17,250 → 17,000
    r._auto_capital(force=True)
    r.assets = SimpleNamespace(now_view={"total": 7_000_000})        # 17,500 → 18,000: 1,000 차이는 무시
    r._auto_capital(force=True)
    assert kr.saver.st["amount"] == 17_000
    kr.saver.st["funded_day"] = dt.date.today().isoformat()          # 오늘 몫을 넣음
    r.advisor = SimpleNamespace(st={"last": {"targets": [{"bucket": "장기 모으기", "pct": 5}]}})
    r._auto_capital(force=True)
    assert kr.saver.st["amount"] == 17_000                           # 내일까지 그대로
    kr.saver.st["funded_day"] = "2000-01-01"
    r._auto_capital(force=True)
    assert kr.saver.st["amount"] < 17_000                            # 다음 날엔 새 목표로
