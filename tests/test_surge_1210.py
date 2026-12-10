"""12-10 급등주 후보: 시초 갭·전일 급등 필터, 후보 정의, 리플레이로 끝까지 돌아가는지."""
from datetime import date, datetime, timedelta

import pytest

from backtest.market_replay import ReplayDataset, replay_day
from backtest.walkforward import candidates, make_settings
from core.clock import KST
from core.models import Candle
from market_data.candle_builder import SymbolSeries

D1, D2, D3 = date(2026, 12, 2), date(2026, 12, 3), date(2026, 12, 4)


def _ser(prev_close, prev_change, open_px):
    s = SymbolSeries("A")
    s.prev_close, s.prev_change = prev_close, prev_change
    t = datetime(2026, 12, 4, 9, 0, tzinfo=KST)
    if open_px:
        s.bars1.append(Candle(symbol="A", interval_min=1, start=t - timedelta(days=1), open=1, high=1, low=1, close=1, volume=1))   # 어제 봉은 무시
        s.bars1.append(Candle(symbol="A", interval_min=1, start=t, open=open_px, high=open_px, low=open_px, close=open_px, volume=1))
    return s, t + timedelta(minutes=10)


def test_day_gate_gap_and_prev():
    s, now = _ser(10_000, 0.12, 10_400)
    assert s.day_gate(now, "09:00", 0.03, 0.10) == ""                 # 갭 +4%, 전일 +12% → 통과
    assert "시초 갭" in s.day_gate(now, "09:00", 0.05, 0)               # 갭 +4% < 5%
    assert "전일" in s.day_gate(now, "09:00", 0, 0.15)                  # 전일 +12% < 15%
    s2, now2 = _ser(None, None, 10_400)
    assert s2.day_gate(now2, "09:00", 0.03, 0) == "시초 갭 모름"         # 전일 종가 모르면 사지 않음
    assert s2.day_gate(now2, "09:00", 0, 0.1) == "전일 등락률 모름"
    s3, now3 = _ser(10_000, 0.0, None)
    assert s3.day_gate(now3, "09:00", 0.03, 0) == "시초 갭 모름"         # 오늘 첫 봉 전
    assert s3.day_gate(now3, "09:00", 0, 0) == ""                     # 필터 꺼짐 → 그대로


@pytest.mark.parametrize("market", ["KR", "US"])
def test_candidates_defined(market):
    c = candidates(market)
    for k in ("gap3_orb", "gap3_orb_st", "gap3_lead", "gap3_lead_wide", "prev10_lead", "prev10_pb"):
        assert k in c
        s = make_settings(market, c[k])
        assert s.strategy.min_gap_pct > 0 or s.strategy.prev_day_min_change > 0
    s = make_settings(market, c["gap3_orb_st"])
    assert s.strategy.name == "orb" and s.risk.exit_mode == "staged" and s.risk.stop_mode == "orb"
    if market == "KR":
        assert make_settings(market, c["gap3_lead"]).strategy.max_vwap_extension == 0.02
    else:
        assert make_settings(market, c["prev10_lead"]).strategy.name == "pullback"


def _day(d, base, n=120, jump_at=20, k=1.004):
    t0 = datetime.combine(d, datetime.min.time(), tzinfo=KST).replace(hour=9)
    out, p = [], base
    for i in range(n):
        o = p
        p = p * (k if jump_at <= i < jump_at + 6 else 1.0)
        out.append({"t": t0 + timedelta(minutes=i), "o": o, "h": max(o, p) + 10, "l": min(o, p) - 10, "c": p,
                    "v": 500_000.0 if jump_at <= i < jump_at + 6 else 50_000.0})
    return out


def _ds():
    # 가: 전일(12-03) 10,000 → 11,500 (+15%) 마감, 오늘 11,500 × 1.05 갭으로 시작해 오름 / 나: 갭 없음
    a = _day(D1, 10_000, jump_at=999) + _day(D2, 10_000, jump_at=10, k=1.024) + _day(D3, 12_075)
    b = _day(D1, 20_000, jump_at=999) + _day(D2, 20_000, jump_at=999) + _day(D3, 20_000)
    pc = {("111110", D3): a[239]["c"], ("222220", D3): 20_000, ("111110", D2): 10_000, ("222220", D2): 20_000}
    return ReplayDataset(bars={"111110": a, "222220": b}, prev_close=pc, names={"111110": "가", "222220": "나"},
                         universe={D3: ["111110", "222220"], D2: ["111110", "222220"]})


@pytest.mark.parametrize("name", ["gap3_orb", "gap3_orb_st", "gap3_lead", "prev10_lead", "prev10_pb"])
async def test_surge_candidates_replay_end_to_end(tmp_path, name):
    s = make_settings("KR", candidates("KR")[name])
    s.scanner.min_trading_amount = 0
    s.scanner.min_rvol = 0
    res = await replay_day(s, _ds(), D3, str(tmp_path / "r.sqlite3"),
                           until=datetime(2026, 12, 4, 10, 59, tzinfo=KST))
    assert "trades" in res
    assert all(t["symbol"] != "222220" for t in res["trades"])      # 갭·전일 급등 없는 종목은 사지 않음


async def test_replay_fills_prev_close_and_change(tmp_path):
    """리플레이에서도 전일 종가·전일 등락률이 채워져야 필터가 실제로 통과할 수 있다 (미래 값은 안 봄)."""
    from backtest.market_replay import ReplayMarket
    from config.settings import Settings
    from core.clock import SimClock
    from engine import Engine
    s = Settings()
    s.mode = "paper"
    s.db_path = str(tmp_path / "x.sqlite3")
    clock = SimClock(datetime(2026, 12, 4, 9, 10, tzinfo=KST), manual=True)
    md = ReplayMarket(_ds(), clock)
    md.day = D3
    e = Engine(s, clock=clock, md=md)
    try:
        await e.scanner._load_history("111110", clock.now())
        ser = e.candles.get("111110")
        d2 = [b for b in _ds().bars["111110"] if b["t"].date() == D2]
        assert ser.prev_close == pytest.approx(d2[-1]["c"])
        assert ser.prev_change == pytest.approx(d2[-1]["c"] / 10_000 - 1, rel=1e-3) and ser.prev_change > 0.10
        ser.bars1.append(Candle(symbol="111110", interval_min=1, start=datetime(2026, 12, 4, 9, 0, tzinfo=KST),
                                open=d2[-1]["c"] * 1.05, high=1, low=1, close=1, volume=1))
        assert ser.day_gate(clock.now(), "09:00", 0.03, 0.10) == ""      # 갭 +5%, 전일 +15% → 통과
    finally:
        e.db.close()
