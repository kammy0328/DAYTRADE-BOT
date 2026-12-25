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


def test_saver_amount_uses_the_same_total_as_the_allocation(monkeypatch):
    """12-25: 배분 비중(8%)은 토스+업비트+보유 현금 전체 기준인데 금액은 토스 계좌(6.7만원)만으로 계산해 하루 1,000원에 머물렀다.
    그리고 '2,000원 미만 차이는 무시'가 1,000 → 2,000원(두 배)도 막았다."""
    from execution.saver import Saver, auto_change
    r = object.__new__(M.Runner)
    kr = _eng()
    kr.saver = Saver(KV())
    kr.saver.st.update(auto=True, on=True, amount=1_000)
    kr.saver.st["basket"][0].update(shares=2, px=23_000.0, invested=46_000.0, carry=754.0)      # 모은 평가액 약 4.7만원
    r.engines = {"KR": kr}
    r.penny = None
    monkeypatch.setattr(M, "set_env_value", lambda *a, **k: None)
    monkeypatch.setattr("config.settings._env", lambda k, d=None, t=str: True)
    r.assets = SimpleNamespace(now_view={"total": 66_936})
    r.advisor = SimpleNamespace(st={"cash": 2_000_000, "last": {"targets": [{"bucket": "장기 모으기", "pct": 8}], "parts": {"upbit": 0}}})
    r._auto_capital(force=True)
    assert kr.saver.st["amount"] == 2_000            # (206.7만원 × 8% − 4.7만원) ÷ 60 ≈ 1,975원 → 2,000원
    r.advisor = SimpleNamespace(st={"last": None})   # 배분 판단이 없으면 예전대로 토스 계좌의 10%
    kr.saver.st["amount"] = 1_000
    r._auto_capital(force=True)
    assert kr.saver.st["amount"] == 1_000
    # 흔들림 방지: 반올림 경계(1,500원)를 살짝 넘나드는 정도로는 바뀌지 않는다
    assert auto_change(1_000, 1_000_000, 0.09, 0) is None          # 1,500원 → 그대로
    assert auto_change(2_000, 1_000_000, 0.09, 0) is None
    assert auto_change(1_000, 1_000_000, 0.12, 0) == 2_000         # 2,000원 → 바꿈
    assert auto_change(17_000, 7_000_000, 0.15, 0) is None and auto_change(17_000, 9_000_000, 0.15, 0) == 22_000


def test_manual_amount_is_not_overridden_and_user_auto_applies_at_once(monkeypatch):
    """12-25: 직접 정한 하루 금액은 프로그램이 되돌리지 않는다. 사용자가 '자동'을 누르면 오늘 몫을 넣었어도 바로 계산한다."""
    import datetime as dt
    from execution.saver import Saver
    r = object.__new__(M.Runner)
    kr = _eng()
    kr.saver = Saver(KV())
    kr.saver.configure(on=True, amount=5_000, manual=True)
    r.engines = {"KR": kr}
    r.penny = None
    monkeypatch.setattr(M, "set_env_value", lambda *a, **k: None)
    monkeypatch.setattr("config.settings._env", lambda k, d=None, t=str: True)
    r.assets = SimpleNamespace(now_view={"total": 7_160_000})
    r.advisor = SimpleNamespace(st={"last": {"targets": [{"bucket": "장기 모으기", "pct": 20}]}})
    for _ in range(3):
        r._auto_capital(force=True)
    assert kr.saver.st["amount"] == 5_000 and kr.saver.st["manual"] and not kr.saver.st["auto"]
    assert callable(kr.saver_auto_cb)
    kr.saver.configure(auto=True)                                     # 사용자가 '자동'으로 되돌림
    kr.saver.st["funded_day"] = dt.date.today().isoformat()            # 오늘 몫은 이미 넣었어도
    kr.saver_auto_cb()
    assert kr.saver.st["amount"] == 24_000 and not kr.saver.st["manual"]
    kr.saver.st["amount"] = 23_000                                     # 평소 계산은 오늘 몫을 넣은 날엔 건드리지 않는다
    r._auto_capital(force=True)
    assert kr.saver.st["amount"] == 23_000
