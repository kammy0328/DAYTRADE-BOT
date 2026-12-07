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


def test_no_exit_at_a_loss_and_funding_accrues(tmp_path):
    m, t = seeded(tmp_path)
    for i in range(14):
        m.on_quote(quote(t + i * 5, 0.005))
    m.funding = {"rate": 0.0001, "time": int(t + 100)}
    m.recent.clear()
    m.on_quote(quote(t + 200, 0.004))
    assert abs(m.state["pos"]["fund"] - 0.0001 / 1.005) < 1e-6      # 숏이 받는 펀딩비
    m.on_quote(quote(t + 300, 0.004))
    assert abs(m.state["pos"]["fund"] - 0.0001 / 1.005) < 1e-6      # 같은 회차는 한 번만
    # z 는 높아졌지만(기준 구간이 내려감) 손익이 비용을 못 넘기면 정리하지 않는다
    m.samples.clear()
    for i in range(600):
        m.samples.append((t - (600 - i) * BUCKET, 0.001 + (0.0005 if i % 2 else -0.0005)))
    m.recent.clear()
    m.on_quote(quote(t + 400, 0.006))
    assert m.z() > 1 and m.state["pos"] is not None
