from datetime import date, datetime, timedelta

from backtest.market_replay import ReplayDataset, ReplayMarket, replay_day
from config.settings import Settings
from core.clock import KST, SimClock

D = date(2026, 12, 4)


def _bars(sym_base: float, n: int = 60, jump_at: int = 20):
    t0 = datetime(2026, 12, 4, 9, 0, tzinfo=KST)
    out, p = [], sym_base
    for i in range(n):
        o = p
        p = p * (1.004 if jump_at <= i < jump_at + 6 else 1.0)
        out.append({"t": t0 + timedelta(minutes=i), "o": o, "h": max(o, p) + 10, "l": min(o, p) - 10, "c": p,
                    "v": 500_000.0 if jump_at <= i < jump_at + 6 else 50_000.0})
    return out


def _ds():
    bars = {"111110": _bars(10_000), "222220": _bars(20_000, jump_at=999)}
    return ReplayDataset(bars=bars, prev_close={("111110", D): 9_600, ("222220", D): 19_500},
                         names={"111110": "가", "222220": "나"}, universe={D: ["111110", "222220"]})


async def test_no_lookahead_in_rankings_and_candles():
    clock = SimClock(datetime(2026, 12, 4, 9, 5, 30, tzinfo=KST), manual=True)
    md = ReplayMarket(_ds(), clock)
    md.day = D
    bars = await md.get_candles_1m("111110", 200)
    assert bars[-1]["t"] == datetime(2026, 12, 4, 9, 4, tzinfo=KST)   # 09:05 봉은 아직 미완성
    ranks = await md.get_rankings()
    r = next(x for x in ranks if x.symbol == "111110")
    assert r.last_price == bars[-1]["c"]


async def test_replay_day_runs_end_to_end(tmp_path):
    s = Settings()
    s.mode = "paper"
    s.risk.catastrophe_stop = False
    s.scanner.min_trading_amount = 0
    s.scanner.min_rvol = 0
    res = await replay_day(s, _ds(), D, str(tmp_path / "r.sqlite3"),
                           until=datetime(2026, 12, 4, 9, 59, tzinfo=KST))
    assert "trades" in res and isinstance(res["signals"], dict)


async def test_replay_engine_is_not_paused(tmp_path):
    """앱 엔진은 '정지'로 시작하지만 리플레이(백테스트·자동 판단) 엔진은 바로 매매해야 한다."""
    from engine import Engine
    s = Settings()
    s.mode = "paper"
    s.db_path = str(tmp_path / "x.sqlite3")
    ds = _ds()
    from backtest.market_replay import ReplayMarket
    from core.clock import SimClock
    clock = SimClock(datetime(2026, 12, 4, 9, 0, tzinfo=KST), manual=True)
    e = Engine(s, clock=clock, md=ReplayMarket(ds, clock))
    assert e.risk.manual_pause is False and not e.interactive
    e.db.close()

