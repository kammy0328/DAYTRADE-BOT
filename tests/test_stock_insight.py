"""내 주식 분석: 차트 지표 계산 · 컨센서스 정리 · 웹 검색 응답 읽기."""
import asyncio
from datetime import datetime, timedelta

from execution.stock_insight import consensus, tech
from intel.claude_api import Claude


def _days(closes):
    t0 = datetime(2026, 6, 1)
    return [{"t": t0 + timedelta(days=i), "o": c, "h": c * 1.01, "l": c * 0.99, "c": c, "v": 1000 + i} for i, c in enumerate(closes)]


def test_tech_uptrend_and_levels():
    t = tech(_days([100 + i for i in range(150)]))
    assert t["trend"].startswith("상승") and t["rsi"] > 70 and "과열" in t["notes"][0]
    assert t["ma"][20] < t["price"] and t["support"] and t["resistance"]
    assert abs(t["ret"][20] - (249 / 229 - 1)) < 1e-9


def test_tech_downtrend_and_short_history():
    t = tech(_days([300 - i for i in range(80)]))
    assert t["trend"].startswith("하락") and t["ma"][120] is None
    assert tech(_days([1, 2, 3])) is None


def test_consensus_without_key():
    out = asyncio.run(consensus(None, "삼성전자", "005930", "KR", None))
    assert "API 키" in out["error"]


def test_consensus_parses_numbers():
    class _C:
        ready = True
        last_error = ""

        async def ask_web_json(self, system, user, schema, **kw):
            assert "005930" in user and "목표주가" in user
            return {"target_avg": "95000", "target_high": 110000, "target_low": None, "summary": "요약"}, \
                [{"title": "a", "url": "https://x"}]
    out = asyncio.run(consensus(_C(), "삼성전자", "005930", "KR", tech(_days([100 + i for i in range(30)]))))
    assert out["target_avg"] == 95000.0 and out["target_low"] is None and out["sources"][0]["url"] == "https://x"


def test_ask_web_json_reads_answer_tool_and_citations(tmp_path):
    class _R:
        def __init__(self, data):
            self.data, self.status = data, 200

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def json(self, content_type=None):
            return self.data

    class _S:
        closed = False

        def __init__(self):
            self.n = 0
            self.bodies = []

        def post(self, url, json=None, headers=None):
            self.n += 1
            self.bodies.append(json)
            if self.n == 1:                     # 긴 검색 → 이어서
                return _R({"stop_reason": "pause_turn", "content": [{"type": "server_tool_use", "name": "web_search"}],
                           "usage": {"input_tokens": 10, "output_tokens": 5, "server_tool_use": {"web_search_requests": 2}}})
            return _R({"stop_reason": "tool_use", "usage": {"input_tokens": 10, "output_tokens": 5},
                       "content": [{"type": "text", "text": "찾았다", "citations": [{"url": "https://n.example/a", "title": "N"}]},
                                   {"type": "tool_use", "name": "answer", "input": {"target_avg": 1, "summary": "s"}}]})
    c = Claude("k", tmp_path / "u.json")
    c._session = _S()
    out, src = asyncio.run(c.ask_web_json("sys", "q", {"type": "object"}))
    assert out == {"target_avg": 1, "summary": "s"} and src == [{"title": "N", "url": "https://n.example/a"}]
    assert c._session.n == 2 and c._session.bodies[0]["tools"][0]["type"].startswith("web_search")
    assert c._session.bodies[1]["messages"][-1]["role"] == "assistant"
    assert abs(c.usage()["usd"] - 0.02) < 0.001          # 검색 2회 $0.02 + 토큰
