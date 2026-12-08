"""상승장 지수 ETF 보유: 강세 판단, 스톱 폭, 자동 판단 후보, 미국만 페이퍼 전환."""
import asyncio
from datetime import datetime
from types import SimpleNamespace

import main
from backtest.walkforward import candidates
from config.settings import Settings
from core.clock import KST, SimClock
from core.models import ExitReason
from execution.portfolio import Portfolio
from execution.risk_manager import RiskManager
from market_data.regime_filter import RegimeFilter

BULL = "069500"


def regime(change=0.006, above=4, below=0):
    s = Settings()
    s.market = "KR"
    rf = RegimeFilter(s, None, None, SimClock(datetime(2026, 12, 8, 11, 0, tzinfo=KST), manual=True))
    for st in rf.indices.values():
        st.prev_close, st.price, st.change = 100.0, 100 * (1 + change), change
        st.above_count, st.below_count = above, below
    rf.lock_reason = rf.evaluate()
    return rf


def test_strong_needs_every_index_up_and_above_ma():
    assert "20이평 위" in regime().strong()
    assert regime(change=0.004).strong() == ""           # +0.5% 미만
    assert regime(above=2).strong() == ""                # 20이평 위 3봉 미만
    rf = regime(change=-0.02)                            # 급락 잠금이면 강세 아님
    assert rf.locked and rf.strong() == ""
    rf = regime()
    next(iter(rf.indices.values())).change = 0.001       # 한 지수라도 약하면 아님
    assert rf.strong() == ""


def test_bull_hold_uses_its_own_trail():
    s = Settings()
    s.market = "KR"
    s.regime.bull_symbols, s.regime.bull_trail_atr = [BULL], 6.0
    clock = SimClock(datetime(2026, 12, 8, 11, 0, tzinfo=KST), manual=True)
    pf = Portfolio(s)
    rm = RiskManager(s, pf, clock)
    rm.hold_symbols = {BULL}
    p = pf.apply_entry_fill(BULL, "KODEX 200", 10, 40000, 30, clock.now(), 39760)
    p.initial_stop = 39760
    clock.advance(60 * 60)
    assert rm.evaluate(p, 40010, clock.now(), atr=40) is None      # 타임컷 없이 보유
    rm.evaluate(p, 40500, clock.now(), atr=40)                       # 고점 40500 - 6×40 = 40260 → 호가 50원 내림 40250
    assert p.stop_price == 40250
    sig = rm.evaluate(p, 40200, clock.now(), atr=40)
    assert sig.reason == ExitReason.TRAILING_STOP and sig.qty == 10


def test_bull_is_a_kr_candidate_only():
    kr, us = candidates("KR"), candidates("US")
    assert kr["mom_bull"]["regime.bull_symbols"] == [BULL]
    assert kr["mom_bull"]["regime.bull_exit_on_weak"] is False
    assert "mom_bull" not in us
    assert Settings().regime.bull_symbols == []                       # 기본값은 꺼짐


def _runner(us_engine, tmp_path, monkeypatch):
    monkeypatch.setattr(main, "ENV_PATH", tmp_path / ".env")
    r = main.Runner.__new__(main.Runner)
    r.us_paper = False
    r.engines = {"US": us_engine}
    r.settings = SimpleNamespace(mode="paper")
    return r


def test_market_mode_refuses_with_live_us_positions(tmp_path, monkeypatch):
    us = SimpleNamespace(mode="live", pf=SimpleNamespace(positions={"AAPL": 1}))
    r = _runner(us, tmp_path, monkeypatch)
    out = asyncio.run(r.set_market_mode("US", True))
    assert not out["ok"] and r.us_paper is False
    assert not asyncio.run(r.set_market_mode("KR", True))["ok"]


def test_market_mode_closes_virtual_positions_then_switches(tmp_path, monkeypatch):
    pos = {"AAPL": 1}

    async def command(cmd):
        assert cmd == "close_all"
        pos.clear()

    us = SimpleNamespace(mode="paper", pf=SimpleNamespace(positions=pos), command=command)
    r = _runner(us, tmp_path, monkeypatch)
    r.us_paper = True
    out = asyncio.run(r.set_market_mode("US", False))
    assert out["ok"] and r.us_paper is False and not pos
    assert "US_PAPER_ONLY=false" in (tmp_path / ".env").read_text()
