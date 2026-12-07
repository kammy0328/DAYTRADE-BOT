from broker.paper_broker import PaperBroker, _Hold
from execution.order_manager import OrderManager
from execution.portfolio import Portfolio
from execution.reconciler import Reconciler
from execution.risk_manager import RiskManager


def rig(settings, clock):
    paper = PaperBroker(settings, clock, cash=10_000_000)
    pf = Portfolio(settings)
    risk = RiskManager(settings, pf, clock)
    om = OrderManager(settings, paper, pf, risk, clock)
    rec = Reconciler(settings, paper, pf, om, risk, clock)
    return paper, pf, risk, rec


async def test_baseline_holdings_are_never_bot_positions(settings, clock):
    paper, pf, risk, rec = rig(settings, clock)
    paper.holdings["005930"] = _Hold(10, 70_000, "삼성전자")   # 사용자가 원래 갖고 있던 주식
    await rec.snapshot_baseline()
    assert pf.baseline == {"005930": 10}
    r = await rec.run()
    assert r["ok"] and "005930" not in pf.positions


async def test_mismatch_enters_safe_mode_and_recovers(settings, clock):
    paper, pf, risk, rec = rig(settings, clock)
    await rec.snapshot_baseline()
    pf.apply_entry_fill("A", "A", 100, 10_000, 0, clock.now(), 9_900)
    paper.holdings["A"] = _Hold(60, 10_000, "A")                  # 브로커에는 60주뿐
    r = await rec.run()
    assert not r["ok"] and risk.safe_mode
    assert pf.positions["A"].qty == 60                            # 브로커 기준으로 보정
    await rec.run()
    await rec.run()
    assert risk.safe_mode == ""                                   # 2회 연속 일치 → 해제


async def test_unknown_bot_holding_is_adopted(settings, clock):
    paper, pf, risk, rec = rig(settings, clock)
    await rec.snapshot_baseline()
    paper.holdings["B"] = _Hold(30, 5_000, "B")                   # 재시작 등으로 장부에서 빠진 봇 보유분
    await rec.run()
    p = pf.positions["B"]
    assert p.adopted and p.qty == 30 and p.stop_price < 5_000
