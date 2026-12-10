"""12-10 인버스 후보: 인버스만 1회 손실 한도 · 더 많이 내린 지수의 인버스 (코스피/코스닥)."""
from types import SimpleNamespace

from backtest.walkforward import candidates, make_settings
from config.settings import Settings
from engine import Engine
from execution.risk_manager import RiskManager


def test_inverse_risk_override_raises_qty_only_when_risk_binds(clock):
    from execution.portfolio import Portfolio
    s = Settings()
    s.risk.capital = 3_000_000
    s.risk.auto_scale = False
    s.risk.max_order_krw = 10_000_000
    rm = RiskManager(s, Portfolio(s), clock)
    rm.event_factor_now = lambda: 1.0
    t = rm.tier()
    base = rm.size(1_240, 1_200, 10_000_000, weight=0.6)                 # 위험 한도: 운용 금액 × 1회 한도 / 손절폭
    more = rm.size(1_240, 1_200, 10_000_000, weight=0.6, risk=t["risk"] * 1.5)
    assert base == int(3_000_000 * t["risk"] / 40) and more > base
    assert more <= int(3_000_000 * 0.6 / 1_240)                           # 비중 한도는 그대로
    assert rm.size(1_240, 1_239, 10_000_000, weight=0.6, risk=0.0075) == rm.size(1_240, 1_239, 10_000_000, weight=0.6)


def _eng(pick, chg):
    e = SimpleNamespace(s=SimpleNamespace(regime=SimpleNamespace(inverse_pick=pick)), INVERSE_INDEX=Engine.INVERSE_INDEX,
                        regime=SimpleNamespace(indices={k: SimpleNamespace(price=1.0 if v is not None else 0.0, change=v or 0.0)
                                                         for k, v in chg.items()}))
    return lambda inv: Engine._pick_inverse(e, inv)


def test_pick_weakest_index_inverse():
    inv = ["114800", "251340"]
    assert _eng("weakest", {"KOSPI": -0.010, "KOSDAQ": -0.020})(inv) == "251340"
    assert _eng("weakest", {"KOSPI": -0.020, "KOSDAQ": -0.010})(inv) == "114800"
    assert _eng("first", {"KOSPI": -0.010, "KOSDAQ": -0.020})(inv) == "114800"     # 기본은 그대로
    assert _eng("weakest", {"KOSPI": None, "KOSDAQ": None})(inv) == "114800"         # 지수 모르면 첫 번째


def test_inverse_candidates_kr_only():
    c = candidates("KR")
    s = make_settings("KR", c["ext2_kqinv_r75"])
    assert s.regime.inverse_symbols == ["114800", "251340"] and s.regime.inverse_pick == "weakest"
    assert s.regime.inverse_risk == 0.0075 and s.regime.inverse_weight == 0.6
    assert make_settings("KR", c["ext2_invr75"]).regime.inverse_symbols == ["114800"]
    assert "ext2_kqinv" not in candidates("US")
