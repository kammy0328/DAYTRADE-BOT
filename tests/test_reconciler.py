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


async def test_external_sell_is_recorded_as_trade(settings, clock):
    """12-11: 토스에서 직접 판 수량은 '직접 매도' 거래로 남긴다 (예전엔 기록 없이 지워 앱 손익이 토스와 달랐다)."""
    paper, pf, risk, rec = rig(settings, clock)
    await rec.snapshot_baseline()
    pf.apply_entry_fill("A", "A", 100, 10_000, 0, clock.now(), 9_900)
    pf.positions["A"].last_price = 10_200
    paper.holdings["A"] = _Hold(60, 10_000, "A")                  # 토스에서 40주를 팜
    changed = []
    rec.on_change = changed.append
    r = await rec.run()
    assert r["ok"] and not risk.safe_mode                         # 사용자가 판 것은 오류가 아님
    assert pf.positions["A"].qty == 60 and changed == ["A"]       # 비상 손절 수량도 다시 맞춤
    t = pf.trades[-1]
    assert t.qty == 40 and t.reason.value == "MANUAL" and t.exit_price == 10_200 and t.net_pnl > 0
    paper.holdings.pop("A")                                        # 나머지도 토스에서 팜
    await rec.run()
    assert "A" not in pf.positions and pf.trades[-1].qty == 60


async def test_user_buys_are_never_adopted(settings, clock):
    """12-11: 장중에 토스에서 직접 산 066910 583주를 봇 몫으로 인수해 4분 뒤 팔았다."""
    paper, pf, risk, rec = rig(settings, clock)
    paper.holdings["066910"] = _Hold(284, 1_900, "손")
    await rec.snapshot_baseline()
    rec.bot_net = lambda sym: 0                                    # 봇이 낸 매수 없음
    paper.holdings["066910"] = _Hold(867, 1_880, "손")           # 사용자가 583주 더 삼
    r = await rec.run()
    assert r["ok"] and "066910" not in pf.positions and pf.baseline["066910"] == 867
    pf.apply_entry_fill("A", "A", 10, 10_000, 0, clock.now(), 9_900)   # 봇 보유 종목을 사용자가 더 삼
    paper.holdings["A"] = _Hold(25, 10_000, "A")
    await rec.run()
    assert pf.positions["A"].qty == 10 and pf.baseline["A"] == 15
    rec.bot_net = lambda sym: 30 if sym == "B" else 0              # 봇이 산 30주 (재시작으로 장부에서 빠짐) + 사용자 5주
    paper.holdings["B"] = _Hold(35, 5_000, "B")
    await rec.run()
    assert pf.positions["B"].qty == 30 and pf.baseline["B"] == 5


async def test_unknown_bot_holding_is_adopted(settings, clock):
    paper, pf, risk, rec = rig(settings, clock)
    await rec.snapshot_baseline()
    paper.holdings["B"] = _Hold(30, 5_000, "B")                   # 재시작 등으로 장부에서 빠진 봇 보유분
    await rec.run()
    p = pf.positions["B"]
    assert p.adopted and p.qty == 30 and p.stop_price < 5_000
