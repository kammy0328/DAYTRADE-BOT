"""12-14 거래대금·단기 수급 후보: 최근 5분 거래대금 계산, 국내 후보로만 리플레이 검증에 올라감."""
from datetime import datetime

from backtest import walkforward
from backtest.auto_tune import label
from core.models import Candle
from market_data.scanner import amount_recent


class _Ser:
    def __init__(self, bars):
        self.bars = bars

    def closed1(self, n):
        return self.bars[-n:]


def test_amount_recent_uses_amount_or_volume_times_close():
    t = datetime(2026, 12, 14, 9, 10)
    bars = [Candle("089590", t, 1, 10, 10, 10, 10, volume=100, amount=0.0) for _ in range(3)]
    bars += [Candle("089590", t, 1, 10, 10, 10, 11000, volume=1, amount=5e8) for _ in range(5)]
    assert amount_recent(_Ser(bars), 5) == 25e8
    assert amount_recent(_Ser(bars[:3]), 5) == 3000.0


def test_flow_candidates_kr_only_with_labels():
    kr = walkforward.candidates("KR")
    assert {"flow_wide", "flow_amt20", "flow_amt50", "flow_amt20_r5"} <= set(kr)
    assert kr["flow_amt20"]["scanner.min_amt5m"] == 2e9 and kr["flow_wide"]["scanner.change_max"] == 0.20
    assert not any(k.startswith("flow_") for k in walkforward.candidates("US"))
    for k in ("flow_wide", "flow_amt20", "flow_amt50", "flow_amt20_r5"):
        assert "수급" in label(k)
    s = walkforward.make_settings("KR", kr["flow_amt50"])
    assert s.scanner.min_amt5m == 5e9 and s.scanner.spike_block_pct == 0.08
