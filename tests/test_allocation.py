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
    eng = {"KR": Eng("KR", "live", 500_000, 5_949_777, saver=Saver()), "US": Eng("US", "live", 75.6, 75.6, fund=FUND, fx=1300.0)}
    it = next(i for i in _alloc(tmp_path, [1350.0] * 260).check(eng) if i["key"] == "us_short")
    assert it["title"].startswith("지금 환전") and "81만원" in it["title"]          # ($700 - $75.6) × 1,300원
    assert any("20일 평균" in w for w in it["why"])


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


def test_plan_turn_off_when_no_idle(tmp_path):
    kr = Eng("KR", "live", 2_000_000, 2_100_000, saver=Saver(on=True, amount=20_000))
    it = next(i for i in Allocator(tmp_path).check({"KR": kr}) if i["key"] == "hold_plan")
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
