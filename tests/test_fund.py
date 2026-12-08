def test_fund_view_counts_affordable(settings):
    from engine import Engine
    settings.mode = "demo"
    settings.market = "US"
    settings.apply_market_defaults()
    settings.risk.capital = 75.61
    e = Engine(settings)
    try:
        e.scanner.cap_stats = {"prices": [5, 12, 30, 60, 80, 150, 220, 400, 500, 900]}
        f = e.fund_view()
        assert f["n"] == 10 and f["ok"] == 4 and f["short"]           # $75 → 1종목 95% → $71 이하만
        assert [l["capital"] for l in f["levels"]] == [700, 1500, 3000]
        assert f["levels"][0]["ok"] == 7                               # $700 → 2종목 48% → $335 이하
        e.scanner.cap_stats = {"prices": [1, 2]}
        assert e.fund_view() is None                                   # 후보가 너무 적으면 안내하지 않음
    finally:
        e.db.close()


def _eng(settings, market, cap, bp, mode="live"):
    from engine import Engine
    settings.mode = "demo"
    settings.market = market
    settings.apply_market_defaults()
    settings.risk.capital = cap
    settings.risk.capital_max = False
    e = Engine(settings)
    e.mode = mode
    e.account = {"buying_power": bp}
    return e


def test_cap_advice_raise_when_short_and_money_available(settings):
    e = _eng(settings, "US", 75.61, 900.0)
    try:
        e.scanner.cap_stats = {"prices": [5, 12, 30, 60, 80, 150, 220, 400, 500, 900]}
        a = e.capital_advice()
        assert a["kind"] == "raise" and a["to"] == 700 and "4종목" in a["why"]     # $700 이면 7/10 → 절반 이상
    finally:
        e.db.close()


def test_cap_advice_deposit_when_no_money(settings):
    e = _eng(settings, "US", 75.61, 76.0)
    try:
        e.scanner.cap_stats = {"prices": [5, 12, 30, 60, 80, 150, 220, 400, 500, 900]}
        a = e.capital_advice()
        assert a["kind"] == "deposit" and a["to"] is None and "환전" in a["why"]
    finally:
        e.db.close()


def test_cap_advice_idle_seed_once_to_validated_floor(settings):
    import asyncio
    e = _eng(settings, "KR", 500_000, 5_949_777)
    try:
        e.scanner.cap_stats = {"prices": [10_000] * 10}                           # 다 살 수 있음 → 부족 아님
        a = e.capital_advice()
        assert a["kind"] == "raise" and a["to"] == 3_000_000                     # 검증 구간 아래 끝까지 한 번에
        e.account = {"buying_power": 5_949_777}
        asyncio.run(e.command("set_capital", 2_000_000))
        assert e.capital_advice() is None                                        # 바꾼 직후 3일은 다시 올리라고 하지 않음
        e.db.kv_set("cap_changed_at:KR", 0, shared=True)
        assert e.capital_advice()["to"] == 3_000_000                             # 3일 뒤: 같은 목표 (또 2배가 아님)
        asyncio.run(e.command("set_capital", 3_000_000))
        e.db.kv_set("cap_changed_at:KR", 0, shared=True)
        assert e.capital_advice() is None                                        # 검증 구간 안이면 더 올리라고 하지 않음
        e.s.risk.capital_max = True
        assert e.capital_advice() is None                                        # '최대'면 제안 없음
    finally:
        e.db.close()


def test_cap_advice_over_buying_power(settings):
    e = _eng(settings, "KR", 5_000_000, 1_234_567)
    try:
        a = e.capital_advice()
        assert a["kind"] == "over" and a["to"] == 1_200_000
    finally:
        e.db.close()
