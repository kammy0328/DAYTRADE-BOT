"""코인 선물 '개인 쏠림 역추세' 페이퍼: 판단 기준, 24시간 보유, 손절, 저장."""
from coin.positioning import COST, HOLD_S, MIN_H, STOP, PositioningPaper, decide, quantile

H = 3600


def test_quantile_matches_linear_interpolation():
    assert quantile([1, 2, 3, 4, 5], 0.5) == 3
    assert abs(quantile([1, 2, 3, 4], 0.95) - 3.85) < 1e-12


def test_decide_needs_history_and_fades_the_crowd():
    hist = [1.0 + (i % 100) / 100 for i in range(MIN_H + 100)]          # 1.00 ~ 1.99 고르게
    assert decide(hist[:100], 5.0)[0] == 0                              # 기록 부족
    side, hi, lo = decide(hist, 1.99)
    assert side == -1 and 1.95 < hi < 1.99                              # 롱 쏠림 → 매도
    assert decide(hist, 1.01)[0] == 1                                   # 숏 쏠림 → 매수
    assert decide(hist, 1.50)[0] == 0


def seeded(tmp_path):
    p = PositioningPaper(tmp_path)
    t0 = 1_800_000_000 // H * H
    for i in range(MIN_H + 200):
        p.hours[t0 + i * H] = 1.0 + (i % 100) / 100
    return p, t0 + (MIN_H + 200) * H


def test_enters_once_per_hour_holds_then_exits(tmp_path):
    p, t = seeded(tmp_path)
    p.hours[t] = 2.5                                                    # 개인이 롱에 크게 쏠림
    assert p.on_hour(t, t + H + 5, 50_000.0) == -1
    assert p.on_hour(t, t + H + 30, 50_100.0) == 0                      # 같은 시간은 한 번만
    pos = p.state["pos"]
    assert pos["side"] == -1 and pos["px"] == 50_000.0
    p.on_price(t + H + HOLD_S - 60, 49_000.0)
    assert p.state["pos"] is not None                                   # 보유 시간이 끝나기 전에는 유지
    p.on_price(t + H + 5 + HOLD_S, 49_000.0)
    tr = p.state["trades"][-1]
    assert p.state["pos"] is None and tr["why"] == f"{HOLD_S // 3600}시간 경과"
    assert abs(tr["net_pct"] - (0.02 - COST)) < 1e-9 and tr["net_krw"] > 0
    assert len(PositioningPaper(tmp_path).state["trades"]) == 1         # 다시 켜도 기록 유지


def test_stop_loss_at_8_percent(tmp_path):
    p, t = seeded(tmp_path)
    p.hours[t] = 0.5                                                    # 숏 쏠림 → 매수
    assert p.on_hour(t, t + H + 5, 50_000.0) == 1
    p.on_price(t + H + 600, 45_900.0)                                   # -8.2%
    tr = p.state["trades"][-1]
    assert tr["why"] == "손절" and abs(tr["net_pct"] - (-STOP - COST)) < 1e-9


def test_no_entry_while_holding(tmp_path):
    p, t = seeded(tmp_path)
    p.hours[t] = 2.5
    p.on_hour(t, t + H + 5, 50_000.0)
    p.hours[t + H] = 0.5
    assert p.on_hour(t + H, t + 2 * H + 5, 50_500.0) == 0 and p.state["pos"]["side"] == -1
