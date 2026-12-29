"""운영 개선: 텔레그램 원격 조작, 호가 기반 진입, 체결 불리함 측정·보정, 순위 합치기."""
import json
import time

import pytest

from core.models import EntrySignal, OrderType, Purpose
from notify.telegram_control import TelegramControl
from tests.test_order_manager import Rig, drain


# ---------------------------------------------------------------- 텔레그램
class FakeEngine:
    def __init__(self):
        self.cmds = []

        class PF:
            positions = {"005930": object()}
        self.pf = PF()

    async def command(self, cmd, arg=None):
        self.cmds.append(cmd)
        return {"ok": True}


def _msg(text, chat="111", date=None):
    return {"chat": {"id": int(chat)}, "text": text, "date": int(date or time.time())}


async def test_telegram_only_registered_chat_and_close_needs_confirm(monkeypatch):
    e = FakeEngine()
    tg = TelegramControl("tok", "111", {"KR": e})
    sent = []

    async def fake_reply(t):
        sent.append(t)
    monkeypatch.setattr(tg, "reply", fake_reply)
    assert await tg.handle(_msg("/kill", chat="999")) is None          # 남의 대화: 무시, 답도 안 함
    assert e.cmds == [] and sent == []
    await tg.handle(_msg("/kill"))
    assert e.cmds == ["halt"]
    await tg.handle(_msg("/close"))
    assert "close_all" not in e.cmds                                   # 확인 전에는 실행 안 함
    await tg.handle(_msg("/confirm"))
    assert e.cmds[-1] == "close_all"
    await tg.handle(_msg("/confirm"))                                  # 확인은 한 번만 유효
    assert e.cmds.count("close_all") == 1
    await tg.handle(_msg("/unkill", date=time.time() - 3600))          # 꺼져 있던 동안 쌓인 명령은 버림
    assert "unhalt" not in e.cmds


# ---------------------------------------------------------------- 호가 기반 진입
@pytest.fixture
def rig(settings, clock):
    settings.execution.order_poll_s = 999
    return Rig(settings, clock)


async def test_entry_uses_best_ask_and_skips_wide_spread(rig):
    rig.tick("A", 10_000, 0)
    book = {"ask": 10_000, "bid": 9_990}

    async def gb(sym):
        return dict(book)
    rig.om.get_book = gb
    o = await rig.om.submit_entry(EntrySignal("A", 10_000, None, "t"), 10, 9_880)
    assert o.order_type == OrderType.LIMIT and o.price == 10_000           # 현재가+1틱(10,010) 대신 매도호가
    await rig.om._cancel(o, "t")
    await drain()
    book.update(ask=10_200, bid=10_000)                                     # 스프레드 2%
    assert await rig.om.submit_entry(EntrySignal("B", 10_100, None, "t"), 10, 9_900) is None
    assert rig.om.spread_skips == 1


async def test_slippage_measured_against_decision_price(rig):
    got = []
    rig.om.on_slippage = lambda p, t, b, q: got.append((p, round(t, 1)))
    await rig.open("A", 10, 10_000)
    assert got and got[0][0] == Purpose.ENTRY.value


def test_fill_penalty_worsens_paper_fills(settings, clock):
    settings.risk.fill_penalty_ticks = 2
    r = Rig(settings, clock)
    fills = []
    r.paper._fill = lambda po, q, px: fills.append(px)
    r.tick("005930", 10_000, 0)
    from broker.paper_broker import _PO
    from core.models import Side
    po = _PO("x", "cx", "005930", Side.BUY, 1, OrderType.LIMIT, 10_010)
    r.paper.orders["x"] = po
    r.tick("005930", 10_000, 100)
    assert fills and fills[0] == 10_030              # 기다리던 10,010 지정가에 체결(더 싸게 쳐주지 않음) + 보정 2틱(10원씩)


# ---------------------------------------------------------------- 실제 vs 리플레이 비교·보정
def test_compare_and_calibrate(tmp_path, monkeypatch):
    import backtest.auto_tune as at
    from config.settings import Settings
    monkeypatch.setattr(at, "DATA_DIR", tmp_path)
    t = at.AutoTuner(Settings())
    days = [f"2026-11-{d:02d}" for d in range(2, 14)]
    t.save({"mom_base": {d: 0.004 for d in days}},
           {"mom_base": {d: {"trades": 2, "slip": {"entry": {"ticks": 0.0}, "exit": {"ticks": 0.0}}} for d in days}}, 0)
    rep = None
    for d in days:
        rep = t.compare_today(d, "mom_base", 0.003, 2, {"entry": {"ticks": 2.1, "n": 2}, "exit": {"ticks": 1.9, "n": 2}},
                              live=True)
    assert rep["gap"] == pytest.approx(-0.001)
    assert rep["penalty_ticks"] == 2 and t.penalty_ticks() == 2
    hist = json.loads(t.calib_path.read_text(encoding="utf-8"))["history"]
    assert len(hist) == len(days)


# ---------------------------------------------------------------- 순위 합치기
async def test_scanner_merges_rankings(settings, clock):
    from broker.base_client import RankingItem
    from market_data.scanner import Scanner
    calls = []

    class MD:
        async def get_rankings(self, kind, count, ex, market="KR"):
            calls.append(kind)
            if kind == "TOP_GAINERS":
                return [RankingItem(1, "B", 10, 9, 0.11, 0, 1e9), RankingItem(2, "A", 10, 9, 0.05, 0, 1e9)]
            return [RankingItem(1, "A", 10, 9, 0.05, 0, 1e9)]

        async def get_stocks(self, syms):
            return {}
    settings.scanner.ranking_kinds = ["MARKET_TRADING_AMOUNT", "TOP_GAINERS"]
    sc = Scanner.__new__(Scanner)
    sc.s, sc.sc, sc.md, sc.clock, sc.info = settings, settings.scanner, MD(), clock, {}
    sc.watch, sc.held = {}, set()
    try:
        await sc.scan()
    except Exception:
        pass
    assert calls == ["MARKET_TRADING_AMOUNT", "TOP_GAINERS"]


# ------------------------------------------------------------------ 자금 규모별 자동 조정 · 실전 성적 감속
def test_capital_tiers():
    from execution.risk_manager import capital_tier
    t = capital_tier(100_000, 1.0, 2, 0.4, 0.005, 5_000_000)
    assert (t["max_positions"], t["weight"]) == (1, 0.95)
    t = capital_tier(2_000_000, 1.0, 2, 0.4, 0.005, 5_000_000)
    assert (t["max_positions"], t["weight"], t["risk"]) == (2, 0.48, 0.008)
    t = capital_tier(10_000_000, 1.0, 2, 0.4, 0.005, 5_000_000)            # 백테스트 기준 구간은 그대로
    assert (t["max_positions"], t["weight"], t["risk"], t["max_order"]) == (2, 0.4, 0.005, 5_000_000)
    t = capital_tier(200_000_000, 1.0, 2, 0.4, 0.005, 5_000_000)
    assert t["max_positions"] == 4 and t["max_order"] == 20_000_000         # 종목당 투입금 상한
    t = capital_tier(75, 1 / 1400, 2, 0.4, 0.005, 3500)                     # 미국 75달러 = 소액
    assert (t["max_positions"], t["weight"]) == (1, 0.95)


def test_small_capital_can_buy_one_share_and_governor_halves_size():
    from datetime import datetime
    from config.settings import Settings
    from core.clock import KST, SimClock
    from execution.portfolio import Portfolio
    from execution.risk_manager import RiskManager
    s = Settings(); s.market = "KR"
    s.risk.capital = 100_000.0
    rm = RiskManager(s, Portfolio(s), SimClock(datetime(2026, 12, 8, 10, 0, tzinfo=KST), manual=True))
    assert rm.size(30_000, 29_600, 1e9) == 3                 # 95,000원 한도 → 3주 (예전 40% 한도로는 1주)
    assert 94_000 < rm.max_affordable_price() < 95_000
    s.risk.auto_scale = False
    assert rm.size(30_000, 29_600, 1e9) == 1
    s.risk.auto_scale = True
    s.risk.capital = 10_000_000.0
    full = rm.size(10_000, 9_900, 1e9)
    assert rm.update_performance(-200_000, 5) and rm.size_factor == 0.5      # 최근 5일 -2% → 절반
    assert rm.size(10_000, 9_900, 1e9) == full // 2 and "절반" in rm.slow_reason
    assert rm.update_performance(-50_000, 5) and rm.size_factor == 1.0       # 회복 → 복귀
