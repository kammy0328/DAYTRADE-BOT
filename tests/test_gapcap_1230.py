"""12-30: 시초 갭이 큰 종목을 빼는 후보. 국내 일봉 10년에서 갭이 클수록 장중(시가→종가)에 더 떨어졌다."""
from datetime import datetime, timedelta

from backtest import explore as ex
from backtest.auto_tune import label
from backtest.walkforward import candidates, make_settings
from core.clock import KST
from market_data.candle_builder import CandleBuilder

D = datetime(2026, 12, 30, tzinfo=KST)


def _ser(open_px, prev=10_000.0):
    b = CandleBuilder()
    b.open_at = lambda ts: D + timedelta(hours=9)
    b.seed_today("A", [{"t": D + timedelta(hours=9, minutes=i), "o": open_px, "h": open_px, "l": open_px, "c": open_px, "v": 10} for i in range(3)],
                 D + timedelta(hours=9, minutes=3))
    s = b.get("A")
    s.prev_close = prev
    return s


def test_gap_cap_blocks_only_big_gaps():
    now = D + timedelta(hours=9, minutes=5)
    g = lambda px, **k: _ser(px).day_gate(now, "09:00", k.get("lo", 0.0), 0.0, k.get("hi", 1.0))      # noqa: E731
    assert g(10_150, hi=0.02) == "" and g(10_200, hi=0.02) == ""
    assert g(10_300, hi=0.02) == "시초 갭 +3.0% > 2%"
    assert g(10_010, hi=0.0) and g(9_900, hi=0.0) == ""                    # 보합·하락 출발만
    assert g(11_500) == ""                                                 # 기본값(1.0)은 아무것도 막지 않는다
    assert g(10_200, lo=0.03).endswith("< 3%") and g(10_400, lo=0.03) == ""   # 갭 하한은 그대로
    assert _ser(10_100, prev=None).day_gate(now, "09:00", 0.0, 0.0, 0.02) == "시초 갭 모름"


def test_candidates_are_korean_only_and_defaults_do_not_change():
    kr, us = candidates("KR"), candidates("US")
    names = {"gapcap2", "gapcap2_b2s", "gapcap2_pm", "gapcap0_pm"}
    assert names <= set(kr) and not names & set(us)
    assert make_settings("KR", {}).strategy.max_gap_pct == make_settings("US", {}).strategy.max_gap_pct == 1.0
    assert make_settings("KR", kr["gapcap2_pm"]).strategy.max_gap_pct == 0.02
    assert {k: v for k, v in kr["gapcap2_pm"].items() if k != "strategy.max_gap_pct"} == kr["b2s_pm_w"]   # 1등에 갭 조건만 얹음
    assert all("갭" in label(n) or "출발" in label(n) for n in names)


def test_exploration_offers_the_cap_in_korea_only():
    f = {m: {x["id"]: x for x in ex.space(m)} for m in ("KR", "US")}
    assert "gcap" in f["KR"] and "gcap" not in f["US"]
