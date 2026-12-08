"""자금 배분 제안 규칙."""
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
    def __init__(self, net, n):
        self._c = {"net": net, "trades": n}

    def cumulative(self):
        return self._c


class Saver:
    def __init__(self, on=False, amount=10000):
        self.st = {"on": on, "amount": amount}

    def view(self):
        return {"on": self.st["on"], "amount": self.st["amount"], "name": "KODEX 200", "max": 1_000_000}


class Eng:
    def __init__(self, market, mode, cap, bp, fund=None, net=0.0, n=0, saver=None, slow="", fx=None):
        self.market, self.mode, self.risk = market, mode, Risk(cap, slow)
        self.account = {"buying_power": bp}
        self._fund, self.db, self.saver, self.fx_krw = fund, DB(net, n), saver, fx
        self.prof = Prof("국내" if market == "KR" else "미국")

    def fund_view(self):
        return self._fund


def test_us_short_suggests_exchange_from_kr(tmp_path):
    fund = {"capital": 75.6, "n": 30, "ok": 4, "short": True, "levels": [{"capital": 700, "ok": 22}]}
    eng = {"KR": Eng("KR", "live", 500_000, 5_949_777, saver=Saver()), "US": Eng("US", "live", 75.6, 75.6, fund=fund, fx=1400.0)}
    items = {i["key"]: i for i in Allocator(tmp_path).check(eng)}
    assert "약 87만원" in items["us_short"]["title"]              # ($700 - $75.6) × 1,400원
    assert items["kr_idle"]["level"] == "info"                     # 국내 주문가능이 운용 금액의 3배 넘게 쉬고 있음


def test_profit_sweep_then_marked(tmp_path):
    sv = Saver(on=True, amount=10_000)
    eng = {"KR": Eng("KR", "live", 2_000_000, 2_100_000, net=200_000, n=12, saver=sv)}
    a = Allocator(tmp_path)
    it = next(i for i in a.check(eng) if i["key"] == "kr_sweep")
    assert it["action"]["arg"] == {"on": True, "amount": 15_000}  # 수익 20만 → 절반 10만 / 20일 = 5천원 추가
    a.mark_swept("KR", it["action"]["sweep"])
    assert not any(i["key"] == "kr_sweep" for i in Allocator(tmp_path).check(eng))   # 덜어 둔 뒤에는 새 수익부터 다시 셈


def test_paper_and_small_profit_make_no_sweep(tmp_path):
    eng = {"KR": Eng("KR", "paper", 2_000_000, 2_100_000, net=900_000, n=40, saver=Saver())}
    assert not any(i["key"] == "kr_sweep" for i in Allocator(tmp_path).check(eng))
    eng = {"KR": Eng("KR", "live", 2_000_000, 2_100_000, net=30_000, n=12, saver=Saver())}
    assert not any(i["key"] == "kr_sweep" for i in Allocator(tmp_path).check(eng))


def test_dismiss_hides_and_notifies_once_a_day(tmp_path):
    eng = {"KR": Eng("KR", "live", 500_000, 500_000, slow="최근 5거래일 손실", saver=Saver())}
    a = Allocator(tmp_path)
    assert [i["key"] for i in a.check(eng)] == ["slow_KR"]
    assert len(a.new_for_today("2026-12-08")) == 1 and a.new_for_today("2026-12-08") == []
    a.dismiss("slow_KR")
    assert a.check(eng) == []
