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


def test_advisor_speaks_only_about_real_money():
    """12-09: 자산배분 판단에서 가상 매매 이야기는 빼고, 실제 돈 바구니만 남긴다."""
    from types import SimpleNamespace
    from execution.advisor import Advisor, live_buckets, strip_paper
    eng = {"KR": SimpleNamespace(mode="live"), "US": SimpleNamespace(mode="paper")}
    pen = SimpleNamespace(view=lambda m: {"mode": "paper"})
    assert live_buckets(eng, pen, None) == ["국내 단타", "장기 모으기", "현금"]
    res = {"summary": "국내 단타만 실제로 굴립니다. 코인과 동전주는 가상 매매라 0%입니다. 현금을 넉넉히 둡니다.",
           "targets": [{"bucket": "국내 단타", "pct": 30, "why": "꾸준합니다."},
                       {"bucket": "동전주", "pct": 0, "why": "가상 매매입니다."},
                       {"bucket": "현금", "pct": 70, "why": "시장이 약합니다. 검증 전 전략이 많습니다."}],
           "moves": [], "watch": ["동전주가 실거래로 바뀌면 다시 봅니다.", "시장 필터가 풀리는지 봅니다."]}
    out = Advisor._clean(res, {}, ["국내 단타", "장기 모으기", "현금"])
    assert out["summary"] == "국내 단타만 실제로 굴립니다. 현금을 넉넉히 둡니다."
    assert [t["bucket"] for t in out["targets"]] == ["국내 단타", "현금"]
    assert out["targets"][1]["why"] == "시장이 약합니다."
    assert out["watch"] == ["시장 필터가 풀리는지 봅니다."]
    assert strip_paper("페이퍼로만 돕니다.") == ""


def test_live_lock_leaves_only_saver_and_cash(_unlocked):
    """12-25: 실거래 잠금 중인데 단타용 45만 원 이동을 권했다 → 잠금 중엔 장기 모으기·현금만 바구니."""
    from types import SimpleNamespace
    from execution.advisor import Advisor, live_buckets
    eng = {"KR": SimpleNamespace(mode="live"), "US": SimpleNamespace(mode="live")}
    assert live_buckets(eng, None, None) == ["국내 단타", "미국 단타", "장기 모으기", "현금"]
    _unlocked.on = True
    assert live_buckets(eng, None, None) == ["장기 모으기", "현금"]
    res = {"summary": "장기 모으기만 채웁니다.", "targets": [{"bucket": "국내 단타", "pct": 12, "why": "x"},
                                                      {"bucket": "장기 모으기", "pct": 10, "why": "y"}, {"bucket": "현금", "pct": 78, "why": "z"}],
           "moves": [], "watch": []}
    out = Advisor._clean(res, {}, live_buckets(eng, None, None))
    assert [t["bucket"] for t in out["targets"]] == ["장기 모으기", "현금"] and round(sum(t["pct"] for t in out["targets"])) == 100


async def test_facts_tell_lock_and_drop_locked_strategy_rows(tmp_path, _unlocked):
    from execution.advisor import Advisor
    adv = Advisor(tmp_path, _runner())
    f = await adv.facts()
    assert "실거래 잠금" not in f
    _unlocked.on = True
    f = await adv.facts()
    assert "켜짐" in f["실거래 잠금"] and f["바구니"] == ["장기 모으기", "현금"]
