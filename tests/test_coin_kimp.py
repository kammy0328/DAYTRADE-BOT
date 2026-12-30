"""코인 김프 헤지 페이퍼: 진입·정리 규칙, 손익 내역(김프/환율/펀딩/비용), 저장."""
from coin.kimp import BUCKET, COST, KimpMonitor, Quote, hedge_pnl


def quote(ts, k, us=50_000.0, fx=1300.0):
    return Quote(ts, us * fx * (1 + k), us, fx * (1 + k), fx)


def seeded(tmp_path, base=1_000_000.0):
    m = KimpMonitor(tmp_path)
    t0 = 1_800_000_000.0
    for i in range(600):                                  # 김프 2% ± 0.5% 로 6일치
        m.samples.append((t0 + i * BUCKET, 0.02 + (0.005 if i % 2 else -0.005)))
    return m, t0 + 600 * BUCKET


def test_pnl_breakdown_separates_kimp_and_fx():
    q0 = quote(0, 0.01)
    # 김프 1% → 3%, 가격은 그대로: 김프 몫만 +2% 안팎
    p = hedge_pnl(q0.kr, q0.us, q0.fx, quote(1, 0.03))
    assert abs(p["kimp"] - 0.0198) < 2e-4 and abs(p["fx"]) < 1e-9
    # 김프 그대로, 환율만 -5%: 전부 환율 영향 (원화 기준 손실)
    p = hedge_pnl(q0.kr, q0.us, q0.fx, quote(1, 0.01, fx=1235.0))
    assert abs(p["kimp"]) < 1e-9 and abs(p["fx"] - (-0.05)) < 1e-9
    # 비트코인 가격이 20% 올라도 헤지돼서 손익은 김프만큼만
    p = hedge_pnl(q0.kr, q0.us, q0.fx, quote(1, 0.01, us=60_000.0))
    assert abs(p["total"] - 0.002) < 1e-4


def test_enters_when_kimp_is_low_and_exits_when_it_recovers(tmp_path):
    m, t = seeded(tmp_path)
    for i in range(14):                                   # 김프가 0.5% 로 떨어짐 (평균 2%, 표준편차 0.5% → z ≈ -3)
        m.on_quote(quote(t + i * 5, 0.005))
    pos = m.state["pos"]
    assert pos and abs(pos["k"] - 0.005) < 1e-9
    m.recent.clear()
    m.on_quote(quote(t + 3600, 0.021))                    # 평균 근처: 아직 정리 조건(z ≥ +1) 아님
    assert m.state["pos"] is not None
    m.recent.clear()
    m.on_quote(quote(t + 7200, 0.035))                    # 평균보다 충분히 높음 → 정리
    assert m.state["pos"] is None and len(m.state["trades"]) == 1
    tr = m.state["trades"][0]
    assert abs(tr["net_pct"] - (tr["kimp_pct"] + tr["fx_pct"] + tr["fund_pct"] - COST)) < 1e-12
    assert tr["net_krw"] > 20_000                         # 100만원 기준 약 +2.7%
    m2 = KimpMonitor(tmp_path)                            # 다시 켜도 기록 유지
    assert len(m2.state["trades"]) == 1


def test_funding_accrues_once_and_exit_does_not_wait_for_profit(tmp_path):
    m, t = seeded(tmp_path)
    for i in range(14):
        m.on_quote(quote(t + i * 5, 0.005))
    m.funding = {"rate": 0.0001, "time": int(t + 100)}
    m.recent.clear()
    m.on_quote(quote(t + 200, 0.004))
    assert abs(m.state["pos"]["fund"] - 0.0001 / 1.005) < 1e-6      # 숏이 받는 펀딩비
    m.on_quote(quote(t + 300, 0.004))
    assert abs(m.state["pos"]["fund"] - 0.0001 / 1.005) < 1e-6      # 같은 회차는 한 번만
    # 기준 구간이 내려가 z 가 높아졌으면 비용을 못 넘겨도 정리한다 (12-30: 이익을 기다리다 30일 끌면 한 번에 -6% 까지 갔다)
    m.samples.clear()
    for i in range(600):
        m.samples.append((t - (600 - i) * BUCKET, 0.001 + (0.0005 if i % 2 else -0.0005)))
    m.recent.clear()
    m.on_quote(quote(t + 400, 0.006))
    assert m.z() > 1 and m.state["pos"] is None
    tr = m.state["trades"][-1]
    assert tr["net_pct"] < 0 and tr["why"] == "김프 회복"


def test_position_is_closed_after_thirty_days(tmp_path):
    m, t = seeded(tmp_path)
    for i in range(14):
        m.on_quote(quote(t + i * 5, 0.005))
    later = t + 30 * 86400 + 60
    m.samples.clear()
    m.samples.extend((later - (600 - i) * BUCKET, 0.02 + (0.005 if i % 2 else -0.005)) for i in range(600))
    m.recent.clear()
    m.on_quote(quote(later, 0.02))
    assert m.state["pos"] is None and m.state["trades"][-1]["why"] == "30일 지남"


async def test_funding_missed_while_the_app_was_off_is_filled(tmp_path, monkeypatch):
    import coin.kimp as K
    m, t = seeded(tmp_path)
    for i in range(14):
        m.on_quote(quote(t + i * 5, 0.005))
    kr = m.state["pos"]["kr"]
    m = KimpMonitor(tmp_path)                                       # 껐다가 이틀 뒤에 켬
    monkeypatch.setattr(K.time, "time", lambda: t + 2 * 86400)
    asked = []
    rows = [{"fundingTime": str(int(t + h * 3600) * 1000), "realizedRate": "0.0001", "fundingRate": "0.0009"} for h in range(-8, 64, 8)]

    async def get(url, **p):
        asked.append(url)
        return {"data": rows[::-1]}
    m._get = get
    await m.catch_up_funding()
    n = sum(1 for h in range(-8, 64, 8) if 0.02 < h <= 48)            # 들어간 뒤 지금까지의 회차만
    assert n == 6 and abs(m.state["pos"]["fund"] - n * 0.0001 * 50_000 * 1300 / kr) < 1e-9
    await m.catch_up_funding()
    assert len(asked) == 1 and abs(m.state["pos"]["fund"] - n * 0.0001 * 50_000 * 1300 / kr) < 1e-9   # 두 번 더하지 않는다


# ------------------------------------------------------------------ 테더만 사고팔기
def uq(ts, ku, fx=1300.0, spread=1.0, ob=True):
    p = fx * (1 + ku)
    return Quote(ts, 50_000 * fx * 1.02, 50_000.0, p, fx, p + spread / 2 if ob else 0.0, p - spread / 2 if ob else 0.0)


def useeded(tmp_path):
    m, t = seeded(tmp_path)
    m.tether.samples.extend((s, k - 0.01) for s, k in m.samples)       # 테더 김프 1% ± 0.5%
    return m, t


def test_tether_buys_at_the_ask_and_sells_at_the_bid(tmp_path):
    m, t = useeded(tmp_path)
    for i in range(14):
        m.on_quote(uq(t + i * 5, -0.005))
    pos = m.tether.state["pos"]
    assert pos and abs(pos["px"] - (1300 * 0.995 + 0.5)) < 1e-9 and m.state["pos"] is None       # BTC 김프는 그대로라 헤지는 안 들어감
    v = m.snapshot()["tether"]["pos"]
    assert abs(v["net_pct"] + 0.001 + 1 / 1293.5) < 2e-5 and abs(v["cost_pct"] + v["net_pct"]) < 2e-5   # 사자마자 = 수수료 + 호가 한 칸
    m.tether.recent.clear()
    m.on_quote(uq(t + 7200, 0.02))
    tr = m.tether.state["trades"][0]
    assert m.tether.state["pos"] is None and abs(tr["px_out"] - (1300 * 1.02 - 0.5)) < 1e-9
    assert abs(tr["net_pct"] - (tr["kimp_pct"] + tr["fx_pct"] - tr["cost_pct"])) < 1e-12 and 0.02 < tr["net_pct"] < 0.025
    assert len(KimpMonitor(tmp_path).tether.state["trades"]) == 1                                  # 다시 켜도 남는다


def test_tether_waits_without_an_order_book_and_when_paused(tmp_path):
    m, t = useeded(tmp_path)
    for i in range(14):
        m.on_quote(uq(t + i * 5, -0.005, ob=False))
    assert m.tether.state["pos"] is None
    m.set_paused(True)
    m.on_quote(uq(t + 100, -0.005))
    assert m.tether.state["pos"] is None
    m.set_paused(False)
    m.on_quote(uq(t + 105, -0.005))
    assert m.tether.state["pos"] is not None
    m.on_quote(uq(t + 110, -0.005, ob=False))                       # 들고 있는데 호가를 못 받음
    s = m.snapshot()["tether"]
    assert s["holding"] and s["pos"] is None
    assert m.reset()["n"] == 1 and m.tether.state["pos"] is None
    m.set_notional(2_000_000)
    assert m.tether.state["notional"] == 2_000_000


async def test_order_book_failure_does_not_stop_the_hedge(tmp_path):
    m = KimpMonitor(tmp_path, fx_source=lambda: 1300.0)

    async def get(url, **p):
        if url.endswith("/orderbook"):
            raise RuntimeError("HTTP 500")
        if "okx" in url:
            return {"data": [{"last": "50000"}]}
        return [{"market": "KRW-BTC", "trade_price": 66_000_000}, {"market": "KRW-USDT", "trade_price": 1310}]
    m._get = get
    q = await m.fetch_quote()
    assert q.kr == 66_000_000 and q.usdt_ask == q.usdt_bid == 0


def test_dashboard_numbers_come_from_the_table(tmp_path, monkeypatch):
    import json
    import backtest.auto_tune as at
    monkeypatch.setattr(at, "DATA_DIR", tmp_path)
    at._PROOF.clear()
    assert at.proof("KR") is None
    days = [f"2026-12-{d:02d}" for d in range(1, 9)]
    body = {"v": at.mver("KR"), "computing": True, "matrix": {at.DEFAULT: dict(zip(days, [0.01, -0.02, -0.01, 0, 0, 0, 0, 0.005])),
                                                               "x": {d: 0.001 for d in days}, "half": {days[0]: 0.5}}}
    (tmp_path / "wf_matrix_kr.json").write_text(json.dumps(body), encoding="utf-8")
    p = at.proof("KR")
    assert (p["days"], round(p["ret"], 4), round(p["mdd"], 4), p["n"], p["plus"], p["computing"]) == (8, -0.015, 0.03, 2, 1, True)
    body["v"] = 0
    (tmp_path / "wf_matrix_us.json").write_text(json.dumps(body), encoding="utf-8")
    assert at.proof("US") is None                                    # 예전 계산 방식의 숫자는 보이지 않는다
