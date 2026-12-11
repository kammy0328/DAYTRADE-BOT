"""토스 기준 판매수익: 이동평균 원가 · 봇/직접/중기 추세 구분 · 달 구분 · 봇 장부와 맞춰 보기."""
from execution.toss_ledger import TossLedger, parse_closed, realized


def _o(oid, sym, side, q, px, at, comm=0.0, tax=0.0, cur="KRW"):
    return parse_closed({"orderId": oid, "symbol": sym, "side": side, "currency": cur,
                         "execution": {"filledQuantity": str(q), "averageFilledPrice": str(px),
                                       "filledAmount": str(q * px), "commission": str(comm), "tax": str(tax),
                                       "filledAt": at}})


def test_parse_skips_unfilled():
    assert parse_closed({"orderId": "x", "execution": {"filledQuantity": "0"}}) is None


def test_moving_average_with_fees():
    # 카페24 (12-09): 50주 23,400 → 23,650, 수수료·세금 합 2,704 → 토스 +9,796
    f = [_o("b", "042000", "BUY", 50, 23400, "2026-12-09T09:43:00+09:00", comm=468),
         _o("s", "042000", "SELL", 50, 23650, "2026-12-09T09:44:18+09:00", comm=473, tax=1763)]
    (r,) = realized(f)
    assert round(r["pnl"]) == 9796 and r["missing"] == 0


def test_blended_average_with_user_shares():
    # 사용자가 먼저 284주 1,900원, 봇이 583주 1,881원 → 583주 1,864원 매도: 원가는 섞인 평균
    f = [_o("u", "066910", "BUY", 284, 1900, "2026-12-01T10:00:00+09:00"),
         _o("b", "066910", "BUY", 583, 1881, "2026-12-11T11:47:00+09:00"),
         _o("s", "066910", "SELL", 583, 1864, "2026-12-11T11:52:00+09:00")]
    (r,) = realized(f)
    avg = (284 * 1900 + 583 * 1881) / 867
    assert abs(r["pnl"] - 583 * (1864 - avg)) < 1e-6


def test_categories_month_and_missing(tmp_path):
    led = TossLedger(tmp_path)
    fills = [_o("u1", "005930", "BUY", 10, 100_000, "2026-11-20T10:00:00+09:00"),
             _o("u2", "005930", "SELL", 10, 106_000, "2026-12-07T10:00:00+09:00"),          # 직접 +60,000
             _o("b1", "114800", "BUY", 100, 1260, "2026-12-09T12:00:00+09:00"),
             _o("b2", "114800", "SELL", 100, 1250, "2026-12-09T12:16:00+09:00"),           # 봇 −1,000
             _o("l1", "069500", "BUY", 1, 30_000, "2026-12-02T15:20:00+09:00"),
             _o("l2", "069500", "SELL", 1, 31_000, "2026-12-03T09:00:00+09:00"),           # 중기 +1,000
             _o("x1", "000660", "SELL", 2, 200_000, "2026-12-04T09:00:00+09:00"),          # 원가 모름
             _o("o1", "035720", "SELL", 1, 1, "2026-11-30T10:00:00+09:00"),                # 지난달
             _o("us", "SH", "BUY", 5, 34.0, "2026-12-10T02:00:00+09:00", cur="USD"),
             _o("us2", "SH", "SELL", 5, 33.9, "2026-12-10T03:00:00+09:00", comm=0.3, cur="USD")]
    led.st["orders"] = {f["id"]: f for f in fills}
    v = led.compute("2026-12", {"b1", "b2"}, {"l1", "l2"}, {("2026-12-09", "114800"): -1000.0})
    kr = v["KR"]
    assert round(kr["mine"]) == 60_000 and round(kr["bot"]) == -1000 and round(kr["lane"]) == 1000
    assert round(kr["total"]) == 60_000 and kr["missing"] == ["000660"] and kr["checks"] == []
    assert round(v["US"]["total"], 2) == -0.8


def test_check_flags_big_difference(tmp_path):
    led = TossLedger(tmp_path)
    fills = [_o("b1", "066910", "BUY", 583, 1881, "2026-12-11T11:47:00+09:00"),
             _o("b2", "066910", "SELL", 583, 1864, "2026-12-11T11:52:00+09:00")]
    led.st["orders"] = {f["id"]: f for f in fills}
    v = led.compute("2026-12", {"b1", "b2"}, set(), {("2026-12-11", "066910"): -15_000.0})
    (c,) = v["KR"]["checks"]
    assert c["symbol"] == "066910" and c["toss"] == -9911 and c["diff"] == -15_000 + 9911


def test_refresh_pages_and_saves(tmp_path):
    import asyncio

    class _C:
        def __init__(self):
            self.calls = []

        async def _request(self, method, path, group, params=None, account=False, priority=5):
            self.calls.append(dict(params))
            if "cursor" not in params:
                return {"orders": [{"orderId": "a", "symbol": "1", "side": "BUY", "currency": "KRW",
                                    "execution": {"filledQuantity": "1", "averageFilledPrice": "10", "filledAt": "2026-12-01T09:00:00+09:00"}}],
                        "nextCursor": "c2", "hasNext": True}
            return {"orders": [], "nextCursor": None, "hasNext": False}
    c = _C()
    led = TossLedger(tmp_path)
    assert asyncio.run(led.refresh(c)) == 1
    assert "from" not in c.calls[0] and c.calls[1]["cursor"] == "c2"
    assert (tmp_path / "toss_orders.json").exists()
    asyncio.run(TossLedger(tmp_path).refresh(c))
    assert "from" in c.calls[-1]                       # 두 번째부터는 최근 5일만
