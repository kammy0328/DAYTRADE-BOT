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
    from engine import Engine

    def no_env(*a, **k):
        raise AssertionError("페이퍼가 실거래 설정 파일을 바꾸면 안 됨")
    monkeypatch.setattr(cs, "set_env_value", no_env)
    shared = TossClient(settings, trading_enabled=True)
    e = Engine(settings, md=shared, shadow=True)
    try:
        assert e.mode == "paper" and e.paper is not None
        assert e.saver is None and e.tuner is None and e.intel is None   # 장기 모으기·자동 판단·AI 는 실거래 쪽만
        assert not e.notifier.enabled
        assert e.risk.manual_pause                                         # 처음엔 꺼진 채로
        assert "paper:KR" in shared._followers and "KR" not in shared._handlers
        await e._set_subs(["005930"])
        assert shared._codes("KR") == ["005930"] and shared._desired["KR"] == []
        assert (await e.command("unhalt"))["ok"] is not False
        assert e.set_capital(3_000_000)["ok"] and e.paper.cash == 3_000_000
        assert e.snapshot(light=True)["shadow"] is True
        assert e.db.kv_get("resume_running:KR", None, shared=True) is None   # 실거래의 켜짐 기록은 건드리지 않음
    finally:
        await e.stop()
        e.db.close()
    assert "paper:KR" not in shared._followers
    e2 = Engine(settings, md=shared, shadow=True)                       # 다시 켜면 켜 둔 상태·가상 금액 그대로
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
