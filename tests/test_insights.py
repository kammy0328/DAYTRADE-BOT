"""페이퍼 vs 실거래 비교, 미국 양도차익, 페이퍼 성적으로 실거래 감속."""
import json

from execution.insights import compare_day, us_tax


def tr(sym, t, ep, xp, qty, net, name=None):
    return {"symbol": sym, "name": name or sym, "entry_time": t, "exit_time": t, "entry_price": ep, "exit_price": xp,
            "qty": qty, "net": net}


def test_compare_matches_same_signal_and_lists_misses():
    live = [tr("A", "2026-12-09T09:10:00+09:00", 10_010, 10_100, 10, 800), tr("B", "2026-12-09T10:00:00+09:00", 5_000, 4_950, 20, -1_100)]
    paper = [tr("A", "2026-12-09T09:11:30+09:00", 10_000, 10_120, 30, 3_300), tr("C", "2026-12-09T11:00:00+09:00", 2_000, 2_050, 100, 4_800)]
    c = compare_day(live, paper)
    assert c["matched"] == 1 and c["live_only"] == ["B"] and c["paper_only"] == ["C"]
    assert round(c["entry_bps"]) == 10 and round(c["exit_bps"]) == 20                   # 실거래가 10bp 비싸게 사고 20bp 싸게 팔았다
    assert c["ret_gap"] < 0


class DB:
    def __init__(self, trades, kv):
        self.t, self.kv = trades, kv

    def _query(self, sql, args=()):
        if "FROM kv" in sql:
            return [{"key": k, "value": json.dumps(v)} for k, v in self.kv.items()]
        return self.t


def test_us_tax_uses_trade_day_fx_and_deduction():
    db = DB([{"day": "2026-03-02", "net": 2_000.0}, {"day": "2026-04-01", "net": -500.0}], {"fx:2026-03-02": 1_400.0, "fx:2026-04-01": 1_300.0})
    t = us_tax(db, 2026, 1_450.0)
    assert t["gain"] == 2_000 * 1_400 - 500 * 1_300 and t["fx_estimated"] == 0
    assert t["left"] == 2_500_000 - t["gain"] and t["tax"] == 0                       # 215만원: 공제 안쪽


def test_risk_slows_live_when_paper_keeps_losing(settings, clock):
    from execution.portfolio import Portfolio
    from execution.risk_manager import RiskManager
    r = RiskManager(settings, Portfolio(settings), clock)
    assert r.update_performance(0.0, 5, -0.035, 10) and r.size_factor == settings.risk.perf_slow_factor
    assert "페이퍼" in r.slow_reason
    assert r.update_performance(0.0, 5, -0.035, 3) and r.size_factor == 1.0            # 표본이 적으면 판단 안 함
