"""12-26 09:01 · 12-27 05:26 PC(1.1.187) 기록: 'Claude review/candidates: 답이 길어 중간에 잘림 · 답 앞부분 ''' .
글이 한 글자도 없는데 잘렸다 (출력 한도 1,400 · 1,800 토큰). 두 배로 다시 물어 결국 답은 받았지만, 토큰이 어디에 쓰였는지
(글이 아닌 다른 블록인지) 기록으로는 알 수 없었다 → 잘렸을 때 받은 블록 종류와 출력 토큰 수를 같은 줄에 남긴다 (동작은 그대로)."""
import asyncio
import logging

from intel.claude_api import Claude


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


def test_cut_answer_logs_block_types_and_output_tokens(tmp_path, caplog):
    c = Claude("sk-test", tmp_path / "u.json", daily_usd=0)
    c._session = S([{"content": [{"type": "thinking", "thinking": "..."}],
                     "usage": {"input_tokens": 10, "output_tokens": 1400}, "stop_reason": "max_tokens"},
                    {"content": [{"type": "text", "text": '{"summary": "끝"}'}], "usage": {}, "stop_reason": "end_turn"}])
    with caplog.at_level(logging.WARNING, logger="claude"):
        assert asyncio.run(c.ask_json("s", "u", max_tokens=1400, purpose="review")) == {"summary": "끝"}
    msgs = [r.getMessage() for r in caplog.records if "잘림" in r.getMessage()]
    assert len(msgs) == 1
    assert "블록 thinking" in msgs[0] and "출력 1400/1400 토큰" in msgs[0]
