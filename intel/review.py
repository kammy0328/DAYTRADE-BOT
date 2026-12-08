"""주간 AI 진단: 한 주 기록(실거래·페이퍼·후보 페이퍼, 페이퍼 비교, 손절 사후 분석, 시간대별 성적, 자주 진 종목)을
Claude 가 읽고 왜 이기고 졌는지와 다음에 시험할 설정을 정리한다.

제안한 설정은 바로 쓰지 않고 AI 전략 후보로 넣어 자동 판단의 리플레이 검증을 똑같이 통과해야만 쓰인다.
계좌 번호·잔고 같은 정보는 보내지 않는다 (수익률·횟수·종목명만).
"""
from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta, timezone

log = logging.getLogger("review")
KST = timezone(timedelta(hours=9))

SYSTEM = (
    "너는 자동 단타 프로그램의 전략 연구원이다. 아래는 지난 한 주 기록이다: 모드별 거래 요약(live=실거래, paper=같은 전략 가상 매매, "
    "cand=후보 전략 가상 매매), 실거래와 페이퍼의 같은 거래 체결 차이, 손절 뒤 60분 가격(recovered=매수가 회복), "
    "진입 시각·요일별 성적, 자동 제외 종목, 리플레이 성적표 상위, 조건에 막혀 안 산 신호의 60분 뒤(blocked_signals: 막힌 이유별 "
    "횟수·60분 뒤 평균·목표 먼저(target_first)·손절 먼저(stop_first)).\n"
    "막힌 신호 자료로 어떤 조건이 기회를 많이 막았는지, 또는 손실을 잘 막았는지도 짚는다.\n"
    "할 일: 1) 이번 주 성적을 숫자로 짧게 요약 2) 이유가 될 만한 발견을 최대 5개 (숫자 근거 필수, 표본이 적으면 적다고 말함) "
    "3) 다음에 시험할 설정 후보 최대 2개 (allowed 목록의 키 1~3개, 범위 지킴, tried 와 같거나 거의 같은 것 금지) "
    "4) 다음 주에 지켜볼 것 최대 3개. 투자 권유나 수익 약속은 하지 않는다. 좋은 후보가 없으면 빈 목록.\n"
    'JSON 하나만 답한다: {"summary":"3문장 이내","findings":["..."],'
    '"candidates":[{"name":"짧은 한국어 이름","overrides":{"키":값},"why":"근거 80자 이내"}],"watch":["..."]}'
)


def _mode_summary(rows: list[dict]) -> dict:
    out = {}
    for m in ("live", "paper", "cand"):
        rs = [r for r in rows if r["mode"] == m]
        if not rs:
            continue
        rets = []
        for r in rs:
            base = float(r["entry_price"] or 0) * float(r["qty"] or 0)
            rets.append(float(r["net"] or 0) / base if base else 0.0)
        reasons: dict[str, int] = {}
        for r in rs:
            reasons[r["reason"]] = reasons.get(r["reason"], 0) + 1
        out[m] = {"trades": len(rs), "win_rate": round(sum(1 for r in rs if (r["net"] or 0) > 0) / len(rs), 3),
                  "ret_sum_pct": round(sum(rets) * 100, 2), "avg_ret_pct": round(sum(rets) / len(rs) * 100, 3),
                  "exit_reasons": reasons}
    return out


def build_input(market: str, rows: list[dict], extras: dict, matrix_top: list, active_label: str, allowed: dict, tried: list) -> dict:
    cmp_ = ((extras.get("compare") or {}).get(market) or {}).get("week")
    times = (extras.get("times") or {}).get(market) or {}
    stops = (extras.get("stops") or {}).get(market) or {}
    return {
        "market": "국내" if market == "KR" else "미국", "strategy_now": active_label,
        "week_by_mode": _mode_summary(rows),
        "paper_vs_live_week": cmp_,
        "candidate_vs_now": (extras.get("cand") or {}).get(market),
        "stops_after_60min": {k: stops.get(k) for k in ("live", "paper")},
        "by_entry_time_60d": [{"t": h["k"], **{m: h.get(m) for m in ("live", "paper")}} for h in times.get("hours", [])],
        "by_weekday_60d": times.get("weekdays", []),
        "auto_excluded": [b["name"] for b in (extras.get("autoblock") or {}).get(market, [])],
        "blocked_signals_30d": (((extras.get("missed") or {}).get(market) or {}).get("sum") or {}).get("rows"),
        "replay_top": matrix_top, "allowed": allowed, "tried": tried[-20:],
    }


async def run(market: str, claude, data: dict) -> dict:
    """Claude 에 묻고 결과(요약·발견·지켜볼 것·후보)를 돌려준다. 후보는 검증·저장까지 한다."""
    from backtest import ai_candidates
    from intel.claude_api import MODEL_SMART
    out = await claude.ask_json(SYSTEM, json.dumps(data, ensure_ascii=False, default=str), MODEL_SMART, 1400, "review")
    if not isinstance(out, dict):
        return {"ok": False, "error": getattr(claude, "last_error", "") or "답을 받지 못했습니다"}
    today = datetime.now(KST).date().isoformat()
    got = ai_candidates.validate(market, out.get("candidates"))
    added = ai_candidates.add_items(market, got, today, source="w")
    return {"ok": True, "summary": str(out.get("summary") or "")[:400],
            "findings": [str(x)[:200] for x in (out.get("findings") or [])][:5],
            "watch": [str(x)[:160] for x in (out.get("watch") or [])][:3],
            "candidates": [{"name": c["name"], "overrides": c["overrides"], "why": c["why"]} for c in added]}
