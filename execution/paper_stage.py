"""가상매매(페이퍼) 수익 단계 (12-23 사용자: '가상매매가 안정될 때까지 실거래 안 함, 수익이 나면 알려 달라').

단계 기준은 매일 점검 도구 tools/paper_progress.py 와 같다 (테스트가 같은지 확인):
  준비      : 아래 둘 다 아님
  수익 전환 : 거래일 5일 이상, 10건 이상, 누적 플러스
  안정      : 거래일 20일 이상, 30건 이상, 앞·뒤 절반(거래일 기준) 모두 플러스, 최대 낙폭 3% 이하
앱이 30분마다 보고 단계가 오르거나 내려가면 텔레그램(PAPER)·앱 기록으로 알린다.
"""
from __future__ import annotations

import json

DEFAULT_SINCE = "2026-12-23"
STAGES = ("준비", "수익 전환", "안정")


def evaluate(trades: list[tuple[str, float]], capital: float) -> dict:
    """trades: (day, net) 를 체결 순서대로."""
    n = len(trades)
    days = sorted({d for d, _ in trades})
    total = sum(x for _, x in trades)
    eq, peak, mdd = capital, capital, 0.0
    for _, x in trades:
        eq += x
        peak = max(peak, eq)
        if peak > 0:
            mdd = max(mdd, (peak - eq) / peak)
    half = len(days) // 2
    first_days, second_days = set(days[:half]), set(days[half:])
    first = sum(x for d, x in trades if d in first_days)
    second = sum(x for d, x in trades if d in second_days)
    halves_ok = half > 0 and first > 0 and second > 0
    stage = STAGES[0]
    if len(days) >= 5 and n >= 10 and total > 0:
        stage = STAGES[1]
    if len(days) >= 20 and n >= 30 and halves_ok and mdd <= 0.03:
        stage = STAGES[2]
    pct = lambda v: round(v / capital * 100, 2) if capital else 0.0  # noqa: E731
    return {"days": len(days), "trades": n, "return_pct": pct(total), "first_half_pct": pct(first),
            "second_half_pct": pct(second), "mdd_pct": round(mdd * 100, 2), "stage": stage, "net": total}


def market_stage(db, capital_default: float, since: str = DEFAULT_SINCE) -> dict:
    """엔진 DB(LoggerDB) 의 mode='paper' 거래로 단계 계산."""
    rows = db._query("SELECT day, net FROM trades WHERE mode='paper' AND day >= ? "
                     "ORDER BY day, COALESCE(exit_time, ''), id", (since,))
    cap = 0.0
    try:                                              # 'paper:shadow_capital' (모드가 붙은 키, 매일 점검 도구와 같은 값)
        rows_c = db._query("SELECT value FROM kv WHERE key='paper:shadow_capital'")
        cap = float(json.loads(rows_c[0]["value"])) if rows_c else 0.0
    except (TypeError, ValueError, KeyError, IndexError):
        cap = 0.0
    out = evaluate([(r["day"], float(r["net"] or 0)) for r in rows], cap if cap > 0 else capital_default)
    out["since"] = since
    return out


def change_text(label: str, old: str | None, r: dict) -> str | None:
    """단계가 바뀌었을 때 알림 문구. 처음 보는 '준비'는 알리지 않는다."""
    new = r["stage"]
    if old == new or (old is None and new == STAGES[0]):
        return None
    up = old is None or STAGES.index(new) > STAGES.index(old)
    head = (f"[{label}] 가상매매 '{new}' 단계" + (" 도달" if up else "로 내려감"))
    body = (f"{r['since']} 부터 거래일 {r['days']}일 · {r['trades']}건 · 수익률 {r['return_pct']:+.2f}% "
            f"(앞 {r['first_half_pct']:+.2f}% / 뒤 {r['second_half_pct']:+.2f}%) · 최대 낙폭 {r['mdd_pct']:.2f}%")
    tail = {"수익 전환": "실거래는 아직 잠겨 있습니다. '안정' 단계(거래일 20일·30건·앞뒤 모두 플러스·낙폭 3% 이하)를 기다립니다.",
            "안정": "실거래 잠금을 풀지는 직접 정하세요 (앱 설정 > 실거래 잠금).",
            "준비": "수익 전환 조건(거래일 5일·10건·누적 플러스)을 다시 채우면 알려 드립니다."}[new]
    return f"{head}\n{body}\n{tail}"


def text(label: str, r: dict) -> str:
    return (f"[{label}] {r['stage']} · 거래일 {r['days']}일 · {r['trades']}건 · 수익률 {r['return_pct']:+.2f}% · "
            f"낙폭 {r['mdd_pct']:.2f}% ({r['since']}~)")


def dumps(x) -> str:
    return json.dumps(x, ensure_ascii=False)
