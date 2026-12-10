"""자동 진단: 실제 결과(실거래·가상)가 같은 날 리플레이(기대)만 못하면 원인을 나눠 보고, 어떤 조치가 자동으로 걸렸는지 적는다.

매일 장 마감 뒤 '실제 vs 리플레이' 비교(compare_today)가 쌓인 기록에서 최근 10번을 본다.
- 기록 부족: 비교 3번 미만
- 정상: 실제 합계가 + 이거나, 리플레이와 차이가 0.5%p 이내
- 신호를 놓침: 실제 거래 수가 리플레이의 절반도 안 됨 → 막힌 신호 후보(조건을 한 단계 푼 것)를 리플레이로 겨룬다
- 체결 차이: 거래 수는 비슷한데 실제가 리플레이보다 0.5%p 넘게 나쁨 → 리플레이 체결을 불리하게 보정(틱)해
  비용에 강한 전략이 뽑히게 한다 (실거래는 10번, 가상은 8번 쌓이면 자동)
- 시장 국면: 리플레이도 손실 → 자동 판단이 다른 후보로 바꾸거나, 모두 나쁘면 관망
고치는 것은 '어떤 후보를 쓸지'와 '리플레이 비용'뿐이다. 손절·손실 한도·주문 규칙은 바꾸지 않는다.
"""
from __future__ import annotations

WINDOW = 10
GAP_PP = 0.005          # 실제가 리플레이보다 이만큼(합계) 넘게 나쁘면 문제로 본다
LANE_BUMP_DAYS = 8      # 가상(동전주) 비교가 이만큼 쌓이고 하루 평균 0.2%p 넘게 나쁘면 체결 보정 +1틱
LANE_BUMP_GAP = -0.002
LANE_BUMP_MAX = 3
LANE_BUMP_EVERY = 5     # 보정을 올린 뒤 이만큼 비교가 더 쌓여야 다시 올린다


def diagnose(hist: list[dict], penalty: int = 0) -> dict:
    rows = [h for h in hist if h.get("actual_pct") is not None and h.get("replay_pct") is not None][-WINDOW:]
    if len(rows) < 3:
        return {"verdict": "기록 부족", "n": len(rows),
                "text": f"실제 vs 리플레이 비교 {len(rows)}번 (3번부터 진단)", "action": "매일 장 마감 뒤 비교를 쌓는 중"}
    a = sum(h["actual_pct"] for h in rows)
    r = sum(h["replay_pct"] for h in rows)
    na = sum(int(h.get("actual_trades") or 0) for h in rows)
    nr = sum(int(h.get("replay_trades") or 0) for h in rows)
    base = {"n": len(rows), "actual": a, "replay": r, "actual_trades": na, "replay_trades": nr, "penalty": penalty}
    head = f"최근 {len(rows)}번: 실제 {a * 100:+.2f}% ({na}회) · 리플레이 {r * 100:+.2f}% ({nr}회)"
    if a >= 0:
        return {**base, "verdict": "정상", "text": head, "action": "그대로 둡니다"}
    if r < 0:
        return {**base, "verdict": "시장 국면", "text": head + " · 리플레이도 손실",
                "action": "자동 판단이 매일 다른 후보와 겨뤄 바꾸고, 모두 나쁘면 관망합니다"}
    if a >= r - GAP_PP:
        return {**base, "verdict": "정상", "text": head + " · 리플레이와 차이 작음", "action": "그대로 둡니다"}
    if nr >= 4 and na < nr * 0.5:
        return {**base, "verdict": "신호를 놓침", "text": head + " · 실제 거래가 리플레이의 절반도 안 됨",
                "action": "막힌 신호가 오른 조건을 한 단계 푼 후보를 리플레이로 겨루게 합니다 (이기면 자동 교체)"}
    return {**base, "verdict": "체결 차이", "text": head + " · 같은 신호인데 실제 체결이 불리",
            "action": f"리플레이 체결을 불리하게 보정합니다 (지금 {penalty}틱) → 비용에 강한 전략이 뽑힙니다"}


def lane_bump(hist: list[dict], cal: dict) -> int | None:
    """가상 매매 탭(동전주)용: 실거래가 없어 체결 보정을 실거래로 못 하므로, 가상 결과가 리플레이보다 꾸준히 나쁘면
    리플레이가 낙관적인 것으로 보고 보정을 1틱 올린다. 올릴 값(새 틱 수) 또는 None."""
    rows = [h for h in hist if h.get("mode") == "paper" and (h.get("actual_trades") or h.get("replay_trades"))]
    last = cal.get("lane_bump_day") or ""
    if len(rows) < LANE_BUMP_DAYS:
        return None
    if last and sum(1 for h in rows if h.get("day", "") > last) < LANE_BUMP_EVERY:
        return None                       # 지난번에 올린 뒤 새 비교가 5번 쌓일 때까지 기다린다
    recent = rows[-LANE_BUMP_DAYS:]
    gap = sum(h["actual_pct"] - h["replay_pct"] for h in recent) / len(recent)
    cur = int(cal.get("replay_pen", cal.get("penalty_ticks", 0)) or 0)
    if gap < LANE_BUMP_GAP and cur < LANE_BUMP_MAX:
        return cur + 1
    return None


# ------------------------------------------------------------------ 실거래 안전장치 (12-10)
GUARD_HALF = (5, -0.01)     # 최근 5번 실거래 비교에서 실제가 리플레이보다 합계 1%p 넘게 나쁘면 수량 절반
GUARD_STOP = (10, -0.02)    # 최근 10번에서 2%p 넘게 나쁘면 실거래 신규 매수 멈춤 (페이퍼는 계속)
GUARD_BACK = -0.005         # 최근 5번 차이가 0.5%p 안으로 돌아오면 원래대로


def live_guard(hist: list[dict], prev: int = 0) -> dict:
    """실거래가 같은 날 리플레이를 못 따라가면 단계적으로 줄인다. 장이 나빠 리플레이도 잃은 날은 차이가 작아 걸리지 않는다.
    반환: {level: 0 정상 · 1 절반 · 2 멈춤, gap5, gap10, n, text}"""
    rows = sorted((h for h in hist if h.get("mode") == "live" and h.get("actual_pct") is not None
                   and h.get("replay_pct") is not None), key=lambda h: h.get("day", ""))
    gaps = [h["actual_pct"] - h["replay_pct"] for h in rows]
    g5 = sum(gaps[-GUARD_HALF[0]:]) if len(gaps) >= GUARD_HALF[0] else None
    g10 = sum(gaps[-GUARD_STOP[0]:]) if len(gaps) >= GUARD_STOP[0] else None
    if g10 is not None and g10 < GUARD_STOP[1]:
        level = 2
    elif g5 is not None and g5 < GUARD_HALF[1]:
        level = 2 if prev == 2 and g10 is not None and g10 < GUARD_STOP[1] / 2 else 1
    elif g5 is not None and g5 >= GUARD_BACK:
        level = 0
    else:
        level = min(prev, 1)              # -1%p ~ -0.5%p: 멈춤은 풀되 절반은 유지 (오락가락하지 않게)
    f = lambda v: "-" if v is None else f"{v * 100:+.2f}%p"   # noqa: E731
    text = (f"실거래 {len(gaps)}일 · 리플레이와 차이 최근 5일 {f(g5)} · 10일 {f(g10)}"
            + ("" if len(gaps) >= GUARD_HALF[0] else " (5일부터 판단)"))
    return {"level": level, "gap5": g5, "gap10": g10, "n": len(gaps), "text": text}
