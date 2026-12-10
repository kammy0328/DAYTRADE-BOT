"""Claude 가 제안하는 전략 후보 (알고리즘 개선을 AI 로).

- 장 마감 뒤 자동 판단이 끝나면, 최근 성적표·아깝게 놓친 신호·실거래 요약을 Claude(Sonnet)에 보내 새 후보를 최대 2개 받는다.
- 후보는 허용 목록의 설정만, 한 후보에 1~3개만 바꿀 수 있다. 범위를 벗어나면 잘라내고, 이상하면 버린다.
- 받은 후보는 다른 후보와 똑같이 리플레이로 계산되고, 기존 교체 규칙(기본보다 1%p 넘게, 앞·뒤 절반 모두 우세)을
  통과할 때만 매매에 쓰인다. AI 가 매매 설정을 직접 바꾸지는 않는다.
- 손절폭·손실 한도·종목 수·1회 위험·비상 손절·주문 경로는 허용 목록에 없다 (바꿀 수 없음).
- 30일 동안 한 번도 뽑히지 않은 AI 후보는 지운다.
"""
from __future__ import annotations

import json
import logging
import re
import time
from datetime import date
from pathlib import Path

from config.settings import DATA_DIR, Settings

log = logging.getLogger("ai_candidates")

MAX_ACTIVE = 2
MAX_KEYS = 3
KEEP_DAYS = 30

# 키: (종류, 최소, 최대) — 진입 고르기와 청산 관리만
WHITELIST: dict[str, tuple] = {
    "scanner.change_min": ("float", 0.01, 0.05),
    "scanner.change_max": ("float", 0.08, 0.30),
    "scanner.min_rvol": ("float", 1.5, 6.0),
    "scanner.spike_block_pct": ("float", 0.03, 0.12),
    "strategy.breakout_lookback": ("int", 3, 15),
    "strategy.vol_mult": ("float", 2.0, 8.0),
    "strategy.max_vwap_extension": ("float", 0.005, 0.04),
    "strategy.min_body_ratio": ("float", 0.3, 0.8),
    "strategy.min_atr_cost_mult": ("float", 1.0, 4.0),
    "strategy.entry_window_end": ("time", None, None),
    "risk.exit_mode": ("enum", ("classic", "staged"), None),
    "risk.first_tp_pct": ("float", 0.005, 0.04),
    "risk.first_tp_sell_ratio": ("float", 0.0, 1.0),
    "risk.trailing_atr_multiplier": ("float", 0.8, 3.0),
    "risk.trailing_min_drop_pct": ("float", 0.004, 0.02),
    "risk.initial_time_cut_sec": ("float", 60.0, 900.0),
    "risk.time_cut_min": ("float", 2.0, 15.0),
    "risk.time_cut_min_progress": ("float", 0.0, 0.01),
}
WINDOW = {"KR": ("09:30", "15:10"), "US": ("10:00", "15:40")}

SYSTEM = (
    "너는 자동 단타 프로그램의 전략 연구원이다. 아래 성적표(최근 거래일 리플레이, 비용 반영)와 오늘 기록을 보고, "
    "다음에 시험해 볼 설정 후보를 제안한다.\n"
    "규칙: 후보는 최대 2개, 각 후보는 허용 목록(allowed)의 키 1~3개만 바꾼다. 범위를 지킨다. 이미 시험한 후보(tried)와 "
    "같거나 거의 같은 것은 내지 않는다. 표본이 20~60일로 짧으니 한두 날에 맞춘 설정(과최적화)은 피하고, 숫자에서 근거를 댄다. "
    "제안은 리플레이 검증을 통과해야만 쓰이므로 과감해도 되지만 이유가 있어야 한다. 좋은 생각이 없으면 빈 목록.\n"
    'JSON 하나만 답한다: {"candidates":[{"name":"짧은 한국어 이름","overrides":{"키":값},"why":"근거 80자 이내"}]}'
)


def path_for(market: str, data_dir: Path | None = None) -> Path:
    return (data_dir or DATA_DIR) / f"ai_candidates_{market.lower()}.json"


def load(market: str, data_dir: Path | None = None) -> dict:
    try:
        d = json.loads(path_for(market, data_dir).read_text(encoding="utf-8"))
        if isinstance(d, dict):
            d.setdefault("items", [])
            return d
    except (OSError, ValueError):
        pass
    return {"items": [], "last_run": "", "tried": []}


def save(market: str, d: dict, data_dir: Path | None = None) -> None:
    p = path_for(market, data_dir)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(d, ensure_ascii=False, indent=1), encoding="utf-8")


def active(market: str, data_dir: Path | None = None) -> dict[str, dict]:
    """walkforward 후보에 합칠 AI 후보 {key: overrides}."""
    return {it["key"]: it["overrides"] for it in load(market, data_dir)["items"][:MAX_ACTIVE]}


def labels(market: str, data_dir: Path | None = None) -> dict[str, str]:
    return {it["key"]: f"AI 후보: {it['name']}" for it in load(market, data_dir)["items"]}


def _clip(key: str, v, market: str):
    kind, lo, hi = WHITELIST[key]
    if kind == "float":
        v = float(v)
        return min(hi, max(lo, v))
    if kind == "int":
        return int(min(hi, max(lo, int(round(float(v))))))
    if kind == "enum":
        if v not in lo:
            raise ValueError(v)
        return v
    if kind == "time":
        if v in ("", None):
            return ""
        if not re.fullmatch(r"\d{2}:\d{2}", str(v)):
            raise ValueError(v)
        a, b = WINDOW.get(market, WINDOW["KR"])
        return min(b, max(a, str(v)))
    raise ValueError(key)


def validate(market: str, cands, base: Settings | None = None) -> list[dict]:
    """Claude 답을 허용 목록·범위로 걸러 낸다. 기본값과 같은 키는 뺀다. 바꾸는 게 없으면 버린다."""
    base = base or _base(market)
    out = []
    for c in (cands if isinstance(cands, list) else [])[:6]:
        if len(out) >= MAX_ACTIVE:
            break
        if not isinstance(c, dict) or not isinstance(c.get("overrides"), dict):
            continue
        ov = {}
        for k, v in list(c["overrides"].items())[:MAX_KEYS]:
            if k not in WHITELIST:
                continue
            try:
                v2 = _clip(k, v, market)
            except (TypeError, ValueError):
                continue
            sec, attr = k.split(".")
            if getattr(getattr(base, sec), attr, None) == v2:
                continue
            ov[k] = v2
        if ov:
            out.append({"name": str(c.get("name") or "AI 후보")[:24], "overrides": ov, "why": str(c.get("why") or "")[:120]})
    return out


def _base(market: str) -> Settings:
    s = Settings()
    s.market = market
    s.apply_market_defaults()
    return s


def add_items(market: str, got: list[dict], today: str, source: str = "", data_dir: Path | None = None) -> list[dict]:
    """검증을 마친 후보를 목록 앞에 넣는다 (이미 시험한 설정은 빼고). 넣은 후보를 돌려준다."""
    d = load(market, data_dir)
    tried = d.setdefault("tried", [])
    seen = {json.dumps(t, sort_keys=True) for t in tried}
    now = time.time()
    new = []
    for i, c in enumerate(got):
        sig = json.dumps(c["overrides"], sort_keys=True)
        if sig in seen:
            continue
        c.update(key=f"ai_{source}{today.replace('-', '')}_{i + 1}", created=today, created_ts=now, source=source)
        new.append(c)
        tried.append(c["overrides"])
    if new:
        d["items"] = (new + d["items"])[:MAX_ACTIVE]
        d["tried"] = tried[-50:]
        save(market, d, data_dir)
    return new


def build_brief(market: str, mat: dict, detail: dict, cands: dict, extra: dict) -> dict:
    """Claude 에 보낼 요약 (성적표 + 허용 목록과 지금 값 + 오늘 기록). 계좌·금액 정보는 넣지 않는다."""
    keys = sorted({d for row in mat.values() for d in row})
    h = len(keys) // 2
    table = []
    for k, row in mat.items():
        days = [d for d in keys if d in row]
        if not days:
            continue
        tr = sum((detail.get(k, {}).get(d) or {}).get("trades") or 0 for d in days)
        table.append({"name": k, "overrides": cands.get(k, {}), "sum_pct": round(sum(row[d] for d in days) * 100, 2),
                      "first_half_pct": round(sum(row.get(d, 0) for d in keys[:h]) * 100, 2),
                      "second_half_pct": round(sum(row.get(d, 0) for d in keys[h:]) * 100, 2), "trades": tr})
    table.sort(key=lambda r: -r["sum_pct"])
    b = _base(market)
    allowed = {k: {"now": getattr(getattr(b, k.split(".")[0]), k.split(".")[1]),
                   "range": list(v[1]) if v[0] == "enum" else ([*WINDOW.get(market, WINDOW["KR"])] if v[0] == "time" else [v[1], v[2]])}
               for k, v in WHITELIST.items()}
    return {"market": "국내" if market == "KR" else "미국", "days": len(keys), "default": "mom_base",
            "switch_rule": "기본보다 합계 1%p 넘게 높고 앞·뒤 절반 모두 기본 이상일 때만 교체",
            "table": table, "allowed": allowed, **extra}


async def propose(market: str, claude, mat: dict, detail: dict, cands: dict, extra: dict,
                  data_dir: Path | None = None, today: str | None = None) -> list[dict]:
    """하루 한 번: Claude 에 새 후보를 받아 저장. 저장한 후보 목록을 돌려준다 (없으면 빈 목록)."""
    from intel.claude_api import MODEL_SMART
    today = today or date.today().isoformat()
    d = load(market, data_dir)
    if d.get("last_run") == today:
        return []
    picked = set(extra.get("picked_recently") or [])
    now = time.time()
    # 오래되고 한 번도 뽑히지 않은 AI 후보는 정리
    d["items"] = [it for it in d["items"] if it["key"] in picked or now - it.get("created_ts", now) < KEEP_DAYS * 86400]
    tried = d.setdefault("tried", [])
    brief = build_brief(market, mat, detail, cands, {**extra, "tried": tried[-20:]})
    # 12-10: 900 은 답이 잘려 두 배로 다시 묻는 일이 잦았다 (한 번 더 내는 비용) → 처음부터 넉넉히
    out = await claude.ask_json(SYSTEM, json.dumps(brief, ensure_ascii=False, default=str), MODEL_SMART, 1800, "candidates")
    d["last_run"] = today
    got = validate(market, (out or {}).get("candidates") if isinstance(out, dict) else None)
    seen = {json.dumps(t, sort_keys=True) for t in tried}
    new = []
    for i, c in enumerate(got):
        sig = json.dumps(c["overrides"], sort_keys=True)
        if sig in seen:
            continue
        c.update(key=f"ai_{today.replace('-', '')}_{i + 1}", created=today, created_ts=now)
        new.append(c)
        tried.append(c["overrides"])
    # 새 후보를 앞에, 최대 개수까지 (자리가 모자라면 오래된 AI 후보부터 뺀다)
    d["items"] = (new + d["items"])[:MAX_ACTIVE]
    d["tried"] = tried[-50:]
    save(market, d, data_dir)
    for c in new:
        log.info("%s AI 전략 후보: %s %s (%s)", market, c["name"], c["overrides"], c["why"])
    return new
