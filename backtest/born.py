"""후보 전략이 '처음 보는 날짜'를 가려내기 (12-29).

후보는 그때까지의 시세를 보고 만들었으므로, 만든 날까지의 성적은 이미 본 문제의 점수다. 12-29 에 PC 표로 세어 보니
12-11 까지 성적으로 고른 국내 1등(+19.6%)은 그 뒤 10거래일 -2.5%(기본 -0.9%), 72개 중 플러스는 5개였다.
→ 후보 페이퍼는 만든 날 뒤의 날짜에서 어땠는지를 먼저 본다.

만든 날: ex_ (조합 탐색) = 올린 날, ai_YYYYMMDD_n = 이름의 날짜, 붙박이 후보 = 아래 표(깃 기록에서 확인), 그 밖에 나중에 생긴 이름은
처음 본 날의 마지막 거래일을 cand_born_<시장>.json 에 적어 둔다.
"""
from __future__ import annotations

import json
import logging
import re

import config.settings as _cs

log = logging.getLogger("born")

BUILTIN = "2026-12-10"                      # 붙박이 후보 대부분은 12-07 ~ 12-10 에 만들었다
LATER = dict.fromkeys(("flow_amt20", "flow_amt20_r5", "flow_amt50", "flow_gap3_prev5", "flow_inst5", "flow_prev10",
                       "flow_wide", "lead_inst5"), "2026-12-14")
NEW_MIN = 5                                 # 새 날짜가 이만큼 쌓여야 판정
NEW_TRADED = 3                              # 새 날짜에 이만큼은 매매했어야 (안 사서 안 잃은 것은 우위가 아님)
KEEP_MARGIN = 0.01                          # 지금 후보보다 이만큼 나아야 바꾼다 (매일 바뀌면 실시간 비교 기록이 쌓이지 않는다)


def _path(market: str):
    return _cs.DATA_DIR / f"cand_born_{market.lower()}.json"


def born_dates(market: str, names, last_day: str) -> dict[str, str]:
    """후보 이름 → 만든 날. 파일이 없을 때 처음 보는 붙박이 이름은 표의 날짜로, 그 뒤에 새로 나타난 이름은 last_day 로 적는다."""
    from backtest import explore
    p = _path(market)
    try:
        seen = {k: str(v) for k, v in json.loads(p.read_text(encoding="utf-8")).items()}
        first = False
    except (OSError, ValueError, AttributeError):
        seen, first = {}, True
    prom = explore.peek(market).get("promoted", {})
    out, added = {}, False
    for n in names:
        m = re.match(r"ai_(\d{4})(\d{2})(\d{2})_", n)
        if m:
            out[n] = "-".join(m.groups())
        elif n.startswith("ex_"):
            out[n] = (prom.get(n) or {}).get("since") or last_day
        else:
            if n not in seen:
                seen[n] = LATER.get(n, BUILTIN) if first or n in LATER else last_day
                added = True
            out[n] = seen[n]
    if added:
        try:
            p.write_text(json.dumps(seen, ensure_ascii=False), encoding="utf-8")
        except OSError:
            log.warning("후보 만든 날 기록 저장 실패", exc_info=True)
    return out


def new_days(row: dict, base: dict, days: list[str], since: str) -> dict:
    """만든 날 뒤 성적과 같은 날 '지금 전략' 성적."""
    ds = [d for d in days if d > since and d in row]
    s, b = sum(row[d] for d in ds), sum(base.get(d, 0.0) for d in ds)
    return {"n": len(ds), "sum": s, "base": b, "traded": sum(1 for d in ds if abs(row[d]) > 1e-12), "since": since}


def choose(rows: dict[str, dict], base: dict, days: list[str], born: dict[str, str], prev: str | None = None) -> tuple[str | None, dict]:
    """후보 페이퍼로 돌릴 전략. 순서:
    1) 새 날짜 5일 넘게에서 지금 전략 이상인 후보가 있으면, 그중 전체 합계 1등
    2) 없으면(모두 졌으면) 새 날짜에서 가장 덜 진 것
    3) 아직 판정할 새 날짜가 없으면 예전처럼 전체 합계 1등
    prev: 지금 돌리는 후보. 같은 단계 안에서 1%p 넘게 나은 것이 없으면 그대로 둔다."""
    if not rows:
        return None, {}
    f = {k: new_days(r, base, days, born.get(k, days[-1] if days else "")) for k, r in rows.items()}
    total = {k: sum(r.get(d, 0.0) for d in days) for k, r in rows.items()}
    judged = [k for k in rows if f[k]["n"] >= NEW_MIN]
    good = [k for k in judged if f[k]["sum"] >= f[k]["base"] - 1e-12 and f[k]["traded"] >= NEW_TRADED]
    if good:
        pool, score, tier = good, total, "good"
    elif judged:
        pool, score, tier = judged, {k: f[k]["sum"] - f[k]["base"] for k in judged}, "least_bad"
    else:
        pool, score, tier = list(rows), total, "no_new"
    best = max(pool, key=lambda k: (score[k], k))
    if prev in pool and tier != "no_new" and score[best] - score[prev] < KEEP_MARGIN:
        best = prev
    return best, {**f[best], "tier": tier}
