"""재료(뉴스·공시) + Claude 판단, Claude 전략 후보: 가짜 응답으로 동작 확인 (실제 API 는 부르지 않음)."""
import asyncio
import json
from datetime import datetime
from types import SimpleNamespace

import pytest

from backtest import ai_candidates as ac
from core.clock import KST
from intel import sources
from intel.claude_api import Claude, parse_json
from intel.materials import Materials, normalize


def test_parse_json_tolerates_wrappers():
    assert parse_json('```json\n{"a": 1}\n```') == {"a": 1}
    assert parse_json('판단: {"label": "호재"} 끝') == {"label": "호재"}
    assert parse_json("없음") is None


def test_normalize_rejects_unknown_and_clamps():
    assert normalize({"label": "대박"}) is None
    j = normalize({"label": "호재", "strength": 9, "risk": 1, "summary": "가" * 80})
    assert j["strength"] == 3 and j["risk"] is True and len(j["summary"]) == 40


def test_budget_blocks_calls(tmp_path):
    c = Claude("sk-test", tmp_path / "u.json", daily_usd=0.01)
    c._add_usage("claude-sonnet-5-5", 10_000, 0, "x")          # $0.02
    assert c.over_budget()
    assert asyncio.run(c.ask_json("s", "u")) is None and "한도" in c.last_error
    assert asyncio.run(Claude("", tmp_path / "v.json").ask_json("s", "u")) is None


def test_dart_poll_groups_by_stock_and_stops_at_seen(monkeypatch):
    pages = {1: {"status": "000", "total_page": 1, "list": [
        {"rcept_no": "20261208000001", "stock_code": "005930", "report_nm": "단일판매ㆍ공급계약체결", "flr_nm": "삼성전자"},
        {"rcept_no": "20261208000002", "stock_code": "", "report_nm": "펀드 공시"}]}}
    calls = []

    async def fake(session, url, params=None, headers=None):
        calls.append(params["page_no"])
        return 200, pages[params["page_no"]]
    monkeypatch.setattr(sources, "_get_json", fake)
    d = sources.Dart("k" * 40)
    now = datetime(2026, 12, 8, 10, 0, tzinfo=KST)
    assert asyncio.run(d.poll(None, now)) == 1
    it = d.for_stock("005930")[0]
    assert it["src"] == "공시" and "공급계약" in it["title"] and it["link"].endswith("20261208000001")
    assert asyncio.run(d.poll(None, now)) == 0                     # 이미 본 접수번호에서 멈춤


def test_naver_falls_back_to_hub_and_remembers(monkeypatch):
    seen = []

    async def fake(session, url, params=None, headers=None):
        seen.append(url)
        if url == sources.NAVER_DEV:
            return 401, {"errorMessage": "Authentication failed"}
        return 200, {"items": [{"title": "<b>삼성</b> 수주", "description": "d", "pubDate": "Tue, 08 Dec 2026 10:01:00 +0900",
                                "originallink": "https://n/1"}]}
    monkeypatch.setattr(sources, "_get_json", fake)
    n = sources.NaverNews("id", "secret")
    out = asyncio.run(n.search(None, "삼성전자"))
    assert out[0]["title"] == "삼성 수주" and n.mode == "hub"
    asyncio.run(n.search(None, "삼성전자"))
    assert seen == [sources.NAVER_DEV, sources.NAVER_HUB, sources.NAVER_HUB]


class FakeClaude:
    def __init__(self, answer):
        self.answer, self.calls, self.key, self.last_error = answer, [], "sk", ""

    @property
    def ready(self):
        return True

    async def ask_json(self, system, user, model=None, max_tokens=0, purpose=""):
        self.calls.append(json.loads(user))
        return self.answer

    def usage(self):
        return {"calls": len(self.calls), "usd": 0.001}

    async def close(self):
        pass


def fake_engine(tmp_path):
    rows = []
    s = SimpleNamespace(secrets=SimpleNamespace(anthropic_api_key="sk", dart_api_key="d" * 40, naver_client_id="", naver_client_secret=""),
                        intel=SimpleNamespace(materials=True, candidates=True, budget_usd=1.0, sec_email=""),
                        db_path=str(tmp_path / "daytrade.sqlite3"))
    w = SimpleNamespace(symbol="005930", name="삼성전자", blocked="", change=0.05)
    e = SimpleNamespace(s=s, market="KR", clock=SimpleNamespace(now=lambda: datetime(2026, 12, 8, 10, 0, tzinfo=KST)),
                        pf=SimpleNamespace(positions={}), scanner=SimpleNamespace(watch={"005930": w}),
                        journal=SimpleNamespace(write=lambda now, k, **d: rows.append({"k": k, **d})),
                        log=lambda *a: None, last_price=lambda s: 70000.0, _inverse=lambda: set(), _bull=lambda: set())
    return e, rows


def test_materials_judges_new_items_once_and_records(tmp_path):
    e, rows = fake_engine(tmp_path)
    m = Materials(e)
    m.claude = FakeClaude({"label": "호재", "strength": 2, "risk": False, "kind": "공급계약", "summary": "대형 공급계약", "why": "매출 30%"})
    m.dart.by_code = {"005930": [{"src": "공시", "id": "dart:1", "title": "단일판매ㆍ공급계약체결", "t": "2026-12-08T09:58"}]}
    m.dart.day, m._dart_at = "20261208", 1e18                     # 이번 회차는 공시를 새로 받지 않음
    asyncio.run(m.tick())
    v = m.view("005930")
    assert v["label"] == "호재" and v["strength"] == 2 and v["items"][0]["title"].startswith("단일판매")
    assert rows and rows[0]["k"] == "material" and rows[0]["label"] == "호재"
    assert m.claude.calls[0]["종목"] == "삼성전자" and m.claude.calls[0]["오늘 등락"] == "+5.0%"
    asyncio.run(m.tick())
    assert len(m.claude.calls) == 1                               # 같은 항목은 다시 묻지 않는다
    assert "호재 1" in m.story()
    m2 = Materials(e)                                             # 다시 켜도 오늘 판단을 이어 받음
    assert m2.view("005930")["label"] == "호재"


def test_materials_off_without_sources(tmp_path):
    e, _ = fake_engine(tmp_path)
    e.s.secrets.dart_api_key = ""
    m = Materials(e)
    assert not m.on and "키가 없어" in m.story()


def test_ai_candidates_whitelist_and_ranges():
    got = ac.validate("KR", [
        {"name": "거래량 완화", "overrides": {"strategy.vol_mult": 2.5, "risk.stop_loss_pct": 0.05, "scanner.min_rvol": 99}},
        {"name": "손절만", "overrides": {"risk.daily_loss_limit": 0.5}},
        {"name": "시간", "overrides": {"strategy.entry_window_end": "08:00", "risk.exit_mode": "yolo"}}])
    assert got[0]["overrides"] == {"strategy.vol_mult": 2.5, "scanner.min_rvol": 6.0}   # 손절은 버리고, 범위는 자름
    assert got[1]["overrides"] == {"strategy.entry_window_end": "09:30"}                 # 허용 안 된 값은 버림
    assert len(got) == 2


def test_ai_propose_saves_and_merges_into_candidates(tmp_path, monkeypatch):
    monkeypatch.setattr(ac, "DATA_DIR", tmp_path)
    fc = FakeClaude({"candidates": [{"name": "돌파 기간 10봉", "overrides": {"strategy.breakout_lookback": 10}, "why": "근거"}]})
    mat = {"mom_base": {"2026-12-01": 0.01, "2026-12-02": 0.0}}
    new = asyncio.run(ac.propose("KR", fc, mat, {}, {"mom_base": {}}, {"picked_recently": ["mom_base"]}, today="2026-12-08"))
    assert new and new[0]["key"] == "ai_20261208_1"
    brief = fc.calls[0]
    assert brief["table"][0]["name"] == "mom_base" and "risk.stop_loss_pct" not in brief["allowed"]
    assert asyncio.run(ac.propose("KR", fc, mat, {}, {}, {}, today="2026-12-08")) == []     # 하루 한 번
    from backtest.walkforward import candidates
    assert candidates("KR")["ai_20261208_1"] == {"strategy.breakout_lookback": 10}
    from backtest.auto_tune import label
    assert label("ai_20261208_1") == "AI 후보: 돌파 기간 10봉"
    # 같은 제안은 다시 넣지 않는다
    assert asyncio.run(ac.propose("KR", fc, mat, {}, {}, {}, today="2026-12-09")) == []


@pytest.mark.parametrize("bad", [None, {"candidates": "x"}, {"candidates": [{"overrides": {"risk.catastrophe_stop": False}}]}])
def test_ai_propose_ignores_bad_answers(tmp_path, monkeypatch, bad):
    monkeypatch.setattr(ac, "DATA_DIR", tmp_path)
    assert asyncio.run(ac.propose("US", FakeClaude(bad), {}, {}, {}, {}, today="2026-12-08")) == []


def test_ask_json_reads_tool_answer_and_trailing_commas(tmp_path):
    """12-09: 자산 배분 답을 JSON 으로 못 읽던 문제 → 도구 형식(schema)으로 받고, 글로 와도 끝 쉼표는 봐준다."""
    import asyncio
    from intel.claude_api import Claude, parse_json
    assert parse_json('설명\n{"a": [1, 2,], "b": 1,}\n') == {"a": [1, 2], "b": 1}

    class R:
        def __init__(self, data): self.data, self.status = data, 200
        async def json(self, content_type=None): return self.data
        async def __aenter__(self): return self
        async def __aexit__(self, *a): return False

    class S:
        closed = False
        def __init__(self, replies): self.replies, self.bodies = replies, []
        def post(self, url, json=None, headers=None):
            self.bodies.append(json)
            return R(self.replies.pop(0))
        async def close(self): pass

    c = Claude("sk-test", tmp_path / "u.json", daily_usd=0)
    c._session = S([{"content": [{"type": "tool_use", "name": "answer", "input": {"targets": [{"bucket": "현금", "pct": 100}]}}],
                     "usage": {"input_tokens": 10, "output_tokens": 5}, "stop_reason": "tool_use"}])
    out = asyncio.run(c.ask_json("s", "u", schema={"type": "object"}))
    assert out == {"targets": [{"bucket": "현금", "pct": 100}]}
    assert c._session.bodies[0]["tool_choice"]["name"] == "answer"
    c._session = S([{"content": [{"type": "text", "text": '{"summary": "잘'}], "usage": {}, "stop_reason": "max_tokens"},
                    {"content": [{"type": "text", "text": '{"summary": "끝"}'}], "usage": {}, "stop_reason": "end_turn"}])
    assert asyncio.run(c.ask_json("s", "u", max_tokens=100)) == {"summary": "끝"}
    assert c._session.bodies[1]["max_tokens"] == 200                      # 잘리면 두 배로 다시


def test_ask_json_retries_without_forced_tool(tmp_path):
    """12-09 화면: 'HTTP 400: tool_choice: type "tool" and "any" are not supported for this model.' → 강제 없이 다시."""
    import asyncio
    from intel.claude_api import Claude

    class R:
        def __init__(self, status, data): self.status, self.data = status, data
        async def json(self, content_type=None): return self.data
        async def __aenter__(self): return self
        async def __aexit__(self, *a): return False

    class S:
        closed = False
        def __init__(self, replies): self.replies, self.bodies = replies, []
        def post(self, url, json=None, headers=None):
            import copy
            self.bodies.append(copy.deepcopy(json))
            st, d = self.replies.pop(0)
            return R(st, d)
        async def close(self): pass

    c = Claude("sk-test", tmp_path / "u.json", daily_usd=0)
    err = {"error": {"message": 'tool_choice: type "tool" and "any" are not supported for this model.'}}
    ok = {"content": [{"type": "tool_use", "name": "answer", "input": {"targets": []}}], "usage": {}}
    c._session = S([(400, err), (200, ok)])
    assert asyncio.run(c.ask_json("s", "u", schema={"type": "object"})) == {"targets": []}
    assert "tool_choice" in c._session.bodies[0] and "tool_choice" not in c._session.bodies[1]
    c._session = S([(200, {"content": [{"type": "text", "text": '{"targets": [1]}'}], "usage": {}})])
    assert asyncio.run(c.ask_json("s", "u", schema={"type": "object"})) == {"targets": [1]}   # 다음부터는 처음부터 강제 없이
    assert "tool_choice" not in c._session.bodies[0]
