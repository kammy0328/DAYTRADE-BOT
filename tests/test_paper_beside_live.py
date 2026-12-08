"""실거래 옆 페이퍼: 시세 연결은 같이 쓰고, 상태·운용 금액·자동 매매 켜짐은 실거래와 따로."""
import pytest

from broker.toss_client import TossClient


def _frame(mk, sym, px=100.0):
    return {"type": "message", "topic": f"trade:{mk}:{sym}", "data": {"price": px, "volume": 1}}


async def test_follower_gets_its_symbols_and_live_keeps_its_own(settings):
    c = TossClient(settings, trading_enabled=False)
    live, paper = [], []
    c.register("KR", on_tick=lambda t: live.append(t.symbol))
    await c.set_tick_subscriptions(["A"], market="KR")
    c.add_follower("paper:KR", "KR", on_tick=lambda t: paper.append(t.symbol))
    c.set_follower_subs("paper:KR", ["A", "B"])
    decl = c._declaration()
    assert {"type": "trade:kr", "codes": ["A", "B"]} in decl          # 실거래 것 먼저, 페이퍼 것을 덧붙여 한 번만 구독
    c.handle_frame(_frame("kr", "A"))
    c.handle_frame(_frame("kr", "B"))
    assert live == ["A"] and paper == ["A", "B"]                      # 실거래는 페이퍼만 보는 종목을 받지 않는다
    c.remove_follower("paper:KR")
    assert c._codes("KR") == ["A"]
    c.handle_frame(_frame("kr", "B"))
    assert live == ["A", "B"]                                         # 페이퍼가 없으면 예전처럼 그대로 넘긴다


async def test_follower_error_does_not_break_live(settings):
    c = TossClient(settings, trading_enabled=False)
    live = []
    c.register("KR", on_tick=lambda t: live.append(t.symbol))
    await c.set_tick_subscriptions(["A"], market="KR")

    def boom(_t):
        raise RuntimeError("x")
    c.add_follower("paper:KR", "KR", on_tick=boom)
    c.set_follower_subs("paper:KR", ["A"])
    c.handle_frame(_frame("kr", "A"))
    assert live == ["A"]


@pytest.fixture
def data_dir(tmp_path, monkeypatch):
    import backtest.auto_tune as at, backtest.walkforward as wf, config.settings as cs
    for mod in (at, wf, cs):
        monkeypatch.setattr(mod, "DATA_DIR", tmp_path)
    return tmp_path


async def test_shadow_engine_is_separate_from_live(settings, data_dir, monkeypatch):
    import config.settings as cs
    from engine import PAPER_CAPITAL, Engine

    def no_env(*a, **k):
        raise AssertionError("페이퍼가 실거래 설정 파일을 바꾸면 안 됨")
    monkeypatch.setattr(cs, "set_env_value", no_env)
    settings.risk.capital = 4_000_000          # 실거래 운용 금액 (페이퍼는 따르지 않음)
    settings.risk.capital_max = True
    shared = TossClient(settings, trading_enabled=True)
    e = Engine(settings, md=shared, shadow=True)
    try:
        assert e.mode == "paper" and e.paper is not None
        assert e.saver is None and e.tuner is None and e.intel is None   # 장기 모으기·자동 판단·AI 는 실거래 쪽만
        assert not e.notifier.enabled
        assert not e.risk.manual_pause                                     # 항상 자동 매매
        assert e.s.risk.capital == PAPER_CAPITAL["KR"] and not e.s.risk.capital_max and e.paper.cash == PAPER_CAPITAL["KR"]
        assert (await e.command("halt"))["ok"] is False and not e.risk.manual_pause   # 끌 수 없다
        assert "paper:KR" in shared._followers and "KR" not in shared._handlers
        await e._set_subs(["005930"])
        assert shared._codes("KR") == ["005930"] and shared._desired["KR"] == []
        assert e.set_capital("max")["ok"] is False                        # 실제 주문가능을 따라가지 않음
        assert e.set_capital(3_000_000)["ok"] and e.paper.cash == 3_000_000
        assert e.capital_advice() is None
        assert e.snapshot(light=True)["shadow"] is True
        assert e.db.kv_get("resume_running:KR", None, shared=True) is None   # 실거래의 켜짐 기록은 건드리지 않음
    finally:
        await e.stop()
        e.db.close()
    assert "paper:KR" not in shared._followers
    e2 = Engine(settings, md=shared, shadow=True)                       # 다시 켜도 가상 금액 그대로, 자동 매매 켜짐
    try:
        assert not e2.risk.manual_pause and e2.s.risk.capital == 3_000_000
    finally:
        e2.db.close()


def test_ui_resolves_paper_keys():
    from ui.server import UIServer
    u = UIServer.__new__(UIServer)
    live, paper = object(), object()
    u.engines, u.paper = {"KR": live}, {"KR": paper}
    assert u._resolve("KR") is live and u._resolve("kr_p") is paper
    assert u._resolve("US_P") is None
    assert u._all_engines() == {"KR": live, "KR_P": paper}


async def test_candidate_paper_uses_own_feed_key_and_journal(settings, data_dir):
    from engine import Engine
    shared = TossClient(settings, trading_enabled=True)
    a = Engine(settings, md=shared, shadow=True)
    settings2 = type(settings)()
    settings2.db_path = settings.db_path + ".cand"
    b = Engine(settings2, md=shared, shadow=True, variant="cand")
    try:
        assert {"paper:KR", "cand:KR"} <= set(shared._followers)
        assert b.journal.base.name == "journal_cand" and a.journal.base.name == "journal"
        assert b.snapshot(light=True)["variant"] == "cand"
    finally:
        for e in (a, b):
            await e.stop()
            e.db.close()
    assert not shared._followers


async def test_paper_requests_capped_to_share_of_group_rate():
    import time
    from broker.rate_limiter import RateLimiter
    rl = RateLimiter({"G": 10}, safety=1.0)
    t0, n = time.monotonic(), 0
    while time.monotonic() - t0 < 1.0:
        await rl.acquire("G", 9)              # 페이퍼 조회만
        n += 1
    assert n <= 10                             # 40% (4/초) + 처음 몇 개 여유, 실거래 몫(6/초 이상)은 남는다
