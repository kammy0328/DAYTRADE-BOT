"""자산 배분 판단 (Claude): 보유 현금 입력 · 판단 형식 정리 · 옮길 돈 알림은 하루 한 번."""
import json
from types import SimpleNamespace


class FakeClaude:
    ready = True
    last_error = ""

    def __init__(self, out):
        self.out, self.calls = out, []

    async def ask_json(self, system, user, model, max_tokens, purpose, schema=None):
        self.calls.append(json.loads(user.split("\n", 1)[1]))
        return self.out


def _runner():
    return SimpleNamespace(engines={}, ui=None, coin=None, crypto=None, penny=None, alloc=None)


async def test_advice_run_clean_and_alert_once(tmp_path):
    from execution.advisor import Advisor
    adv = Advisor(tmp_path, _runner())
    assert adv.set_cash(3_000_123)["ok"] and adv.st["cash"] == 3_000_000
    out = {"summary": "현금이 많아 미국 단타 몫을 늘립니다", "targets": [{"bucket": "국내 단타", "pct": 30}, {"bucket": "현금", "pct": 30},
                                                               {"bucket": "미국 단타", "pct": 60}],
           "moves": [{"from": "보유 현금", "to": "토스 달러(미국 주식)", "krw": 1234567, "urgency": "이번 주", "why": "미국 몫"},
                     {"from": "업비트 원화", "to": "토스 원화", "krw": -5, "urgency": "지금"},
                     {"from": "토스 원화", "to": "토스 달러(미국 주식)", "krw": 100000, "urgency": "여유 있을 때"}]}
    cl = FakeClaude(out)
    r = await adv.run(cl, force=True)
    assert r["ok"] and cl.calls[0]["보유 현금(사용자 입력)"]["원"] == 3_000_000 and cl.calls[0]["총자산(원)"] == 3_000_000
    L = r["result"]
    assert round(sum(t["pct"] for t in L["targets"])) == 100                         # 합이 100 이 되게
    assert [m["krw"] for m in L["moves"]] == [1_230_000, 100_000]                    # 음수는 빼고 1만원 단위
    assert len(r["alerts"]) == 1 and "1,230,000원" in r["alerts"][0]                  # '여유 있을 때'는 알림 없이 화면에만
    r2 = await adv.run(cl, force=True)
    assert r2["ok"] and r2["alerts"] == []                                           # 같은 방향은 하루 한 번
    v = Advisor(tmp_path, _runner()).view()                                          # 다시 켜도 남아 있다
    assert v["cash"] == 3_000_000 and v["last"]["summary"].startswith("현금")


async def test_advice_without_claude_or_bad_answer(tmp_path):
    from execution.advisor import Advisor
    adv = Advisor(tmp_path, _runner())
    assert not (await adv.run(None, force=True))["ok"]
    r = await adv.run(FakeClaude("아무 말"), force=True)
    assert not r["ok"] and adv.st["last"] is None
