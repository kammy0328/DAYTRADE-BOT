"""막힌 신호에서 나온 후보: 어떤 조건에 막힌 신호가 그 뒤 '목표 먼저'에 닿은 경우가 '손절 먼저'보다 확실히 많으면
그 조건만 한 단계 낮춘 설정을 자동 판단 후보로 넣는다. 넣기만 하고, 바꿀지는 똑같이 리플레이 성적과 신뢰도로 정한다.

- 거래량 부족(RVOL) → 거래량 기준 1.5배부터 (이미 있는 '2배' 후보보다 한 단계 더)
- 시장 필터(5분봉 이평 아래) → 이평 아래 3봉 → 6봉일 때만 잠금
최근 5거래일 이상 · 같은 이유 8번 이상 · 목표 먼저가 손절 먼저의 1.5배 넘을 때만.
"""
from __future__ import annotations

import json
from pathlib import Path

from config.settings import DATA_DIR

MIN_DAYS, MIN_N, RATIO = 5, 8, 1.5
RULES = {
    "RVOL 부족": ("miss_rvol15", "모멘텀 돌파 (막힌 신호 → 거래량 1.5배부터)", {"scanner.min_rvol": 1.5}),
    "시장 필터": ("miss_regime6", "모멘텀 돌파 (막힌 신호 → 시장 잠금 6봉부터)", {"regime.below_ma_bars": 6}),
}


def _rows(market: str, data_dir: Path | None) -> list[dict]:
    from execution.insights import missed_summary
    try:
        recs = json.loads(((data_dir or DATA_DIR) / f"missed_{market.lower()}.json").read_text(encoding="utf-8")).get("recs", [])
    except (OSError, ValueError):
        return []
    sm = missed_summary(recs)
    if not sm or sm["days"] < MIN_DAYS:
        return []
    return [r for r in sm["rows"] if r["n"] >= MIN_N and r["target_first"] > max(1, r["stop_first"]) * RATIO]


def active(market: str, data_dir: Path | None = None) -> dict[str, dict]:
    out = {}
    for r in _rows(market, data_dir):
        rule = RULES.get(r["block"])
        if rule:
            out[rule[0]] = dict(rule[2])
    return out


def labels() -> dict[str, str]:
    return {k: lb for k, lb, _ in RULES.values()}
