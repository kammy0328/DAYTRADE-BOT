"""자금 배분 판단."""
import asyncio

from execution.allocation import Allocator


class Risk:
    def __init__(self, cap, slow=""):
        self.capital, self._slow = cap, slow

    def to_dict(self):
        return {"slow_reason": self._slow}


class Prof:
    def __init__(self, label):
        self.label = label


class DB:
    def __init__(self, net, n, recent=()):
        self._c, self._r = {"net": net, "trades": n}, list(recent)

    def cumulative(self):
        return self._c

    def recent_trades(self, limit=20):
        return [{"net": x} for x in self._r[:limit]]

    def kv_get(self, key, default=None, shared=False):
        return getattr(self, "kv", {}).get(key, default)


class Saver:
    def __init__(self, on=False, amount=10000, basket=None):
        self.st = {"on": on, "amount": amount}
        self.basket = basket or [{"symbol": "069500", "weight": 1.0}]

    def view(self):
        return {"on": self.st["on"], "amount": self.st["amount"], "name": "KODEX 200", "max": 1_000_000, "basket": self.basket}


class RS:
    def __init__(self, cap):
        self.capital, self.capital_max = cap, False


class S:
    def __init__(self, cap):
        self.risk = RS(cap)


class Eng:
    def __init__(self, market, mode, cap, bp, fund=None, net=0.0, n=0, recent=(), saver=None, slow="", fx=None):
        self.market, self.mode, self.risk, self.s = market, mode, Risk(cap, slow), S(cap)
        self.account = {"buying_power": bp}
        self._fund, self.db, self.saver, self.fx_krw = fund, DB(net, n, recent), saver, fx
        self.prof = Prof("국내" if market == "KR" else "미국")
        self.cmds, self.logs = [], []

    def fund_view(self):
        return self._fund

    def _avail_capital(self, bp):
        return bp

    def capital_advice(self):              # 실제 엔진처럼: 총액 계획이 있으면 그대로 알림으로
        return getattr(self, "cap_plan", None)

    def _round_cap(self, v):
        unit = (100_000 if v >= 1_000_000 else 10_000) if self.market == "KR" else (50 if v >= 500 else 10)
        return float(int(v // unit) * unit)

    async def command(self, cmd, arg=None):
        self.cmds.append((cmd, arg))
        return {"ok": True}

    def log(self, level, msg, cat=""):
        self.logs.append(msg)


FUND = {"capital": 75.6, "n": 30, "ok": 4, "short": True, "levels": [{"capital": 700, "ok": 22}]}


def _alloc(tmp_path, fx_hist):
    a = Allocator(tmp_path)
    a.fx_hist = fx_hist
    return a


def test_fx_now_when_below_average_and_small(tmp_path):
    eng = {"KR": Eng("KR", "live", 500_000, 20_000_000, saver=Saver()), "US": Eng("US", "live", 75.6, 75.6, fund=FUND, fx=1300.0)}
    al = _alloc(tmp_path, [1350.0] * 260)
    it = next(i for i in al.check(eng) if i["key"] == "us_short")
    us_to = al.cap_plan["targets"]["US"]
    assert us_to == 4300                                   # 자산 계획이 정한 미국 목표까지 채우는 환전 (단타 합계 자산의 60%)
    assert it["title"].startswith("지금 환전") and "549만원" in it["title"]   # ($4,300 - $75.6) × 1,300원
    assert any("20일 평균" in w for w in it["why"])


def test_capital_plan_fills_kr_floor_first_then_us(tmp_path):
    kr, us = Eng("KR", "live", 2_000_000, 12_000_000, saver=Saver()), Eng("US", "live", 75.6, 75.6, fund=FUND, fx=1300.0)
    al = _alloc(tmp_path, [1350.0] * 260)
    items = al.check({"KR": kr, "US": us})
    t = al.cap_plan["targets"]
    # 자산 1,210만 - 비상금 121만 = 1,089만, 단타 한도 726만: 국내 300만 → 미국 $1,500 이상이라 390만까지 → 남는 36만은 2:1
    assert t["KR"] == 3_200_000 and t["US"] == 3050
    assert kr.cap_plan["to"] == 3_200_000 and "내 자산 기준" in kr.cap_plan["title"]
    assert us.cap_plan["to"] is None and "달러로 바꾼 뒤" in us.cap_plan["why"]   # 환전 전엔 적용 버튼 없음
    assert any(i["key"] == "cap_KR_plan" and i["action"]["arg"] == 3_200_000 for i in items)


def test_capital_plan_counts_holdings_but_never_sells(tmp_path):
    kr = Eng("KR", "live", 2_000_000, 2_500_000, saver=Saver())
    kr.account.update({"stock_value": 20_000_000, "stock_other": 15_000_000, "stock_saver": 5_000_000})
    al = _alloc(tmp_path, [1350.0] * 260)
    al.check({"KR": kr})
    w = " ".join(al.cap_plan["why"])
    assert "내 자산 2,250만원" in w and "직접 1,500만원" in w and "장기 500만원" in w
    assert al.cap_plan["targets"]["KR"] == 2_500_000 and "주식으로 묶인 돈은 팔지 않음" in w   # 현금까지만
    assert kr.cap_plan["to"] == 2_500_000


def test_capital_plan_skips_us_below_minimum_and_weak_markets(tmp_path):
    kr, us = Eng("KR", "live", 2_000_000, 3_600_000, saver=Saver()), Eng("US", "live", 75.6, 75.6, fund=FUND, fx=1300.0)
    al = _alloc(tmp_path, [1350.0] * 260)
    al.check({"KR": kr, "US": us})
    assert al.cap_plan["targets"]["US"] == 75.6 and us.cap_plan is None and any("$700" in w for w in al.cap_plan["why"])
    small = Eng("KR", "live", 500_000, 500_000, saver=Saver())
    al.check({"KR": small})
    assert small.cap_plan is None and al.cap_plan["targets"]["KR"] == 500_000   # 줄이자고 하지 않는다
    weak = Eng("KR", "live", 2_000_000, 9_000_000, saver=Saver(), n=12, recent=[-5, -3, 2, -4, 1])
    al.check({"KR": weak})
    assert weak.cap_plan is None                           # 성적이 약하면 늘리지 않는다


def test_capital_plan_waits_after_recent_change_and_small_gaps(tmp_path):
    kr = Eng("KR", "live", 2_000_000, 5_000_000, saver=Saver())
    import time as _t
    kr.db.kv = {"cap_changed_at:KR": _t.time() - 3600}
    al = _alloc(tmp_path, [1350.0] * 260)
    al.check({"KR": kr})
    assert kr.cap_plan is None and kr.cap_target is not None   # 바꾼 지 3일 안이면 올리기 제안 쉼
    kr2 = Eng("KR", "live", 3_000_000, 3_400_000, saver=Saver())
    al.check({"KR": kr2})
    assert kr2.cap_plan is None                                 # 차이가 작으면 제안 안 함


def test_capital_plan_only_live(tmp_path):
    kr = Eng("KR", "paper", 2_000_000, 50_000_000, saver=Saver())
    al = _alloc(tmp_path, [1350.0] * 260)
    al.check({"KR": kr})
    assert al.cap_plan is None and kr.cap_plan is None


def test_fx_split_when_above_average(tmp_path):
    eng = {"KR": Eng("KR", "live", 500_000, 5_949_777, saver=Saver()), "US": Eng("US", "live", 75.6, 75.6, fund=FUND, fx=1400.0)}
    it = next(i for i in _alloc(tmp_path, [1350.0] * 260).check(eng) if i["key"] == "us_short")
    assert it["title"].startswith("환전 5거래일 나눠서")


def test_fx_held_when_us_edge_weak(tmp_path):
    us = Eng("US", "live", 75.6, 75.6, fund=FUND, fx=1300.0, n=12, recent=[-5, -3, 2, -4, 1])
    eng = {"KR": Eng("KR", "live", 500_000, 5_949_777, saver=Saver()), "US": us}
    it = next(i for i in _alloc(tmp_path, [1350.0] * 260).check(eng) if i["key"] == "us_short")
    assert it["level"] == "warn" and "보류" in it["title"]


THREE = [{"symbol": "069500", "weight": 1 / 3}, {"symbol": "360750", "weight": 1 / 3}, {"symbol": "411060", "weight": 1 / 3}]


def test_plan_from_idle_cash(tmp_path):
    kr = Eng("KR", "live", 2_000_000, 5_949_777, saver=Saver())
    it = next(i for i in Allocator(tmp_path).check({"KR": kr}) if i["key"] == "hold_plan")
    # 쉬는 돈 = 594.9만 − 200만 − 비상금 59.5만 = 335.5만 → 250거래일 → 하루 13,000원 (1천원 단위)
    assert it["action"]["arg"]["amount"] == 13_000 and len(it["action"]["arg"]["basket"]) == 3
    assert it["title"].startswith("장기 모으기 시작") and it["action"]["label"] == "수락"


def test_plan_quiet_when_same_and_decline_holds(tmp_path):
    kr = Eng("KR", "live", 2_000_000, 5_949_777, saver=Saver(on=True, amount=13_000, basket=THREE))
    assert not any(i["key"] == "hold_plan" for i in Allocator(tmp_path).check({"KR": kr}))       # 이미 같은 계획
    kr2 = Eng("KR", "live", 2_000_000, 5_949_777, saver=Saver())
    a = Allocator(tmp_path)
    a.check({"KR": kr2})
    a.decline("hold_plan")
    assert not any(i["key"] == "hold_plan" for i in Allocator(tmp_path).check({"KR": kr2}))      # 30일 동안 다시 묻지 않음


def test_plan_adds_profit_share(tmp_path):
    good = [5000] * 15 + [-1000] * 5                                             # 손익비 15, 작은 운용 금액 → 수익의 25%
    kr = Eng("KR", "live", 2_000_000, 2_600_000, net=200_000, n=20, recent=good, saver=Saver())
    it = next(i for i in Allocator(tmp_path).check({"KR": kr}) if i["key"] == "hold_plan")
    # 쉬는 돈 0 (260만 − 200만 − 비상금 50만 = 10만 → 하루 400원) + 수익 20만 × 25% / 20일 = 2,500 → 2,000원
    assert it["action"]["arg"]["amount"] == 2_000 and any("25%" in w for w in it["why"]) and it["action"]["sweep"] == 200_000


def test_plan_turn_off_when_no_idle(tmp_path, monkeypatch):
    kr = Eng("KR", "live", 2_000_000, 2_100_000, saver=Saver(on=True, amount=20_000))
    a = Allocator(tmp_path)
    assert not any(i["key"] == "hold_plan" for i in a.check({"KR": kr}))        # 잠깐 그런 건지 30분 지켜봄
    import execution.allocation as al_mod
    t0 = al_mod.time.time()
    monkeypatch.setattr(al_mod.time, "time", lambda: t0 + 31 * 60)
    it = next(i for i in a.check({"KR": kr}) if i["key"] == "hold_plan")
    assert it["action"]["arg"]["on"] is False and "끄기" in it["title"]


def test_auto_apply_only_when_enabled(tmp_path):
    kr = Eng("KR", "live", 2_000_000, 5_949_777, saver=Saver())
    a = Allocator(tmp_path)
    a.check({"KR": kr})
    assert asyncio.run(a.auto_apply({"KR": kr})) == [] and kr.cmds == []
    a.set_auto(True)
    done = asyncio.run(a.auto_apply({"KR": kr}))
    assert len(done) == 1 and kr.cmds[0][0] == "save_config"


def test_paper_makes_no_sweep_and_dismiss(tmp_path):
    eng = {"KR": Eng("KR", "paper", 2_000_000, 9_100_000, net=900_000, n=40, saver=Saver())}
    assert not any(i["key"] == "hold_plan" for i in Allocator(tmp_path).check(eng))   # 페이퍼에서는 계획하지 않음
    eng = {"KR": Eng("KR", "live", 500_000, 500_000, slow="최근 5거래일 손실", saver=Saver())}
    a = Allocator(tmp_path)
    assert [i["key"] for i in a.check(eng)] == ["slow_KR"]
    assert len(a.new_for_today("2026-12-08")) == 1 and a.new_for_today("2026-12-08") == []
    a.dismiss("slow_KR")
    assert a.check(eng) == []


def test_us_live_gets_minimum_even_when_budget_is_tight(tmp_path):
    # 12-08 실제 상황: 국내 주문가능 600만원, 미국 $75.61 → 예전엔 미국 목표 0 이라 환전 제안이 없었다
    kr, us = Eng("KR", "live", 3_000_000, 6_000_000, saver=Saver()), Eng("US", "live", 75.61, 75.61, fund=FUND, fx=1320.0)
    al = _alloc(tmp_path, [1350.0] * 260)
    items = al.check({"KR": kr, "US": us})
    assert al.cap_plan["targets"]["US"] == 700
    assert al.cap_plan["targets"]["KR"] == 3_000_000                  # 국내는 줄이자고 하지 않는다
    fx_item = next(i for i in items if i["key"] == "us_short")
    assert "환전" in fx_item["title"] and "82만원" in fx_item["title"]   # ($700 - $75.61) × 1,320원
    assert us.cap_plan and us.cap_plan["to"] is None and "달러로 바꾼 뒤" in us.cap_plan["why"]


def test_fx_suggested_before_us_open_and_with_max_capital(tmp_path):
    # 12-08 저녁 실제: 미국 장 시작 전(후보 없음 → fund_view 없음) · 미국 운용 금액 '최대' → 예전엔 아무 알림도 없었다
    kr = Eng("KR", "live", 3_000_000, 6_000_000, saver=Saver())
    us = Eng("US", "live", 75.61, 75.61, fund=None, fx=1320.0)
    us.s.risk.capital_max = True
    al = _alloc(tmp_path, [1350.0] * 260)
    items = al.check({"KR": kr, "US": us})
    fx_item = next(i for i in items if i["key"] == "us_short")
    assert "82만원" in fx_item["title"] and "목표 $700" in fx_item["why"][0]
    assert us.cap_plan and us.cap_plan["to"] is None and "미국 계좌에 약 82만원 채우기" in us.cap_plan["title"]



def test_plan_change_needs_stable_amount_and_not_same_day(tmp_path, monkeypatch):
    import execution.allocation as al_mod
    # 12-08 실제: 수락 후 잔고가 바뀌는 중에 9,000 → 6,000 → 9,000 으로 계속 바뀌던 문제
    sv = Saver(on=True, amount=9_000, basket=THREE)
    kr = Eng("KR", "live", 3_000_000, 5_000_000, saver=sv)
    a = Allocator(tmp_path)
    t0 = al_mod.time.time()
    assert not any(i["key"] == "hold_plan" for i in a.check({"KR": kr}))       # 처음 보면 기다림
    monkeypatch.setattr(al_mod.time, "time", lambda: t0 + 10 * 60)
    assert not any(i["key"] == "hold_plan" for i in a.check({"KR": kr}))       # 10분은 아직
    monkeypatch.setattr(al_mod.time, "time", lambda: t0 + 31 * 60)
    it = next(i for i in a.check({"KR": kr}) if i["key"] == "hold_plan")
    assert "9,000원 →" in it["title"]
    sv.view_plan_from = True
    orig = sv.view
    sv.view = lambda: {**orig(), "plan_from": "plan:" + al_mod.time.strftime("%Y-%m-%d")}
    assert not any(i["key"] == "hold_plan" for i in a.check({"KR": kr}))       # 오늘 수락한 계획은 오늘 다시 안 바꿈


def test_no_turn_off_suggestion_when_capital_auto(tmp_path):
    """12-09 버그: 운용 금액 '자동'이면 단타 = 주문가능 전부로 계산돼 '쉬는 돈 없음 → 장기 모으기 끄기'를 제안했다."""
    kr = Eng("KR", "live", 5_959_172, 5_959_172, saver=Saver(on=True, amount=12_000, basket=THREE))
    kr.s.risk.capital_max = True
    a = Allocator(tmp_path)
    for _ in range(3):
        assert not any(i["key"] == "hold_plan" for i in a.check({"KR": kr}))
    kr2 = Eng("KR", "live", 2_000_000, 5_949_777, saver=Saver(on=True, amount=12_000, basket=THREE))
    kr2.saver.st["auto"] = True                                  # 하루 금액 자동이면 계획 제안도 없음
    assert not any(i["key"] == "hold_plan" for i in Allocator(tmp_path).check({"KR": kr2}))


def test_no_plan_suggestion_when_amount_is_set_by_hand(tmp_path):
    """12-25: 하루 금액을 사용자가 직접 정했으면(manual) 프로그램이 금액·끄기를 다시 제안하지 않는다."""
    kr = Eng("KR", "live", 2_000_000, 5_949_777, saver=Saver())
    assert any(i["key"] == "hold_plan" for i in Allocator(tmp_path / "a").check({"KR": kr}))      # 대조: 표시가 없으면 제안이 나온다
    kr.saver.st["manual"] = True
    assert not any(i["key"] == "hold_plan" for i in Allocator(tmp_path / "b").check({"KR": kr}))
