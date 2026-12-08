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
