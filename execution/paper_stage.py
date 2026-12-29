"""가상매매(페이퍼) 수익 단계 (12-23 사용자: '가상매매가 안정될 때까지 실거래 안 함, 수익이 나면 알려 달라').

단계 기준은 매일 점검 도구 tools/paper_progress.py 와 같다 (테스트가 같은지 확인):
  준비      : 아래 둘 다 아님
  수익 전환 : 거래일 5일 이상, 10건 이상, 누적 플러스
  안정      : 거래일 20일 이상, 30건 이상, 앞·뒤 절반(거래일 기준) 모두 플러스, 최대 낙폭 3% 이하
앱이 30분마다 보고 단계가 오르거나 내려가면 텔레그램(PAPER)·앱 기록으로 알린다.

12-26 사용자: '페이퍼 성과가 괜찮다 싶으면 이제 실거래 모드 해도 된다고 텔레그램으로 알려 달라'.
→ '안정'에 오르면 "실거래 전환 기준을 채웠습니다" 라고 따로 알린다 (끌 수 없는 종류 PAPER_READY, 켜는 방법·지금 자동 판단 포함).
  '안정'에서 내려가면 그것도 같은 종류로 알린다 (실거래를 켜 둔 상태일 수 있으므로). 잠금은 프로그램이 풀지 않는다.
"""
from __future__ import annotations

import json

DEFAULT_SINCE = "2026-12-23"
CMP_MIN = 10                              # 같은 날 리플레이와 이만큼 비교됐을 때만 '안정' 보류 조건을 본다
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


def start_day(db, since: str = DEFAULT_SINCE) -> str:
    """성적을 세기 시작하는 날. 가상 체결 계산 방식이 바뀌면 그 뒤로 새로 센다 (kv 'fill_model', note_fill_model 이 적음)."""
    try:
        r = db._query("SELECT value FROM kv WHERE key='paper:fill_model'")
        s = str((json.loads(r[0]["value"]) or {}).get("since") or "") if r else ""
    except (TypeError, ValueError, KeyError, IndexError, AttributeError):
        s = ""
    return max(since, s)


def note_fill_model(db, model: int, first_day: str) -> bool:
    """가상 매매 엔진이 켜질 때: 체결 방식이 바뀌었으면 first_day 부터 새로 세도록 적는다. 바뀌었으면 True.
    12-29: 예전 방식은 실제보다 건당 0.08%p 후해, 섞어서 세면 '실거래 해도 된다'가 너무 일찍 나온다."""
    cur = db.kv_get("fill_model", None)
    if isinstance(cur, dict) and cur.get("v") == model:
        return False
    db.kv_set("fill_model", {"v": model, "since": first_day})
    return True


def gate(r: dict, cmp: dict | None) -> dict:
    """같은 날 리플레이와 비교한 결과를 붙인다. 가상은 플러스인데 같은 날 리플레이 합계가 0 이하면 '안정'을 보류한다
    (전략을 고르는 계산과 실거래 전환을 정하는 성적이 서로 다르면, 어느 쪽도 믿고 켤 근거가 되지 못한다)."""
    if not cmp or not cmp.get("n"):
        return r
    out = {**r, "cmp": {k: cmp[k] for k in ("n", "act", "rep", "verdict")}}
    if r["stage"] == STAGES[2] and cmp["n"] >= CMP_MIN and cmp["rep"] <= 0:
        out["stage"] = STAGES[1]
        out["hold"] = f"같은 날 리플레이 {cmp['n']}일 합계가 {cmp['rep'] * 100:+.2f}% 라 보류"
    return out


def market_stage(db, capital_default: float, since: str = DEFAULT_SINCE) -> dict:
    """엔진 DB(LoggerDB) 의 mode='paper' 거래로 단계 계산."""
    since = start_day(db, since)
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


READY = STAGES[2]                         # 이 단계가 '실거래 전환 기준'
RULE_READY = "거래일 20일·30건·앞뒤 절반 모두 플러스·최대 낙폭 3% 이하"


def is_ready_change(old: str | None, new: str) -> bool:
    """'안정'에 오르거나 '안정'에서 내려가는 변화인가 (실거래를 켤지·계속할지와 이어지는 알림 → 끌 수 없는 종류로 보낸다)."""
    return old != new and READY in (old, new)


def change_text(label: str, old: str | None, r: dict, locked: bool | None = None, judge: str = "") -> str | None:
    """단계가 바뀌었을 때 알림 문구. 처음 보는 '준비'는 알리지 않는다.
    locked: 실거래 잠금 상태 (None 이면 모름). judge: 지금 실거래 쪽 자동 판단 이름 ('안정' 알림에 같이 적는다)."""
    new = r["stage"]
    if old == new or (old is None and new == STAGES[0]):
        return None
    up = old is None or STAGES.index(new) > STAGES.index(old)
    body = (f"{r['since']} 부터 거래일 {r['days']}일 · {r['trades']}건 · 수익률 {r['return_pct']:+.2f}% "
            f"(앞 {r['first_half_pct']:+.2f}% / 뒤 {r['second_half_pct']:+.2f}%) · 최대 낙폭 {r['mdd_pct']:.2f}%")
    if new == READY:
        head = f"[{label}] 가상매매가 실거래 전환 기준을 채웠습니다 ('안정' 단계)"
        lines = [f"미리 정한 기준({RULE_READY})을 모두 채워, 실거래를 켜도 되는 조건이 됐습니다."]
        if locked is False:
            lines.append("실거래 잠금은 이미 풀려 있습니다.")
        else:
            lines.append("켜려면 앱 설정 > 실거래 잠금에서 직접 푸세요. 프로그램이 대신 풀지 않습니다.")
        if judge:
            lines.append(f"지금 실거래 쪽 자동 판단: {judge}" + (" (관망이면 잠금을 풀어도 그날은 사지 않습니다)" if "관망" in judge else ""))
        lines.append("가상매매 성적이 실거래 성적을 보장하지는 않습니다 (체결가·수량이 다를 수 있음). 기준에서 벗어나면 다시 알립니다.")
        return "\n".join([head, body, *lines])
    head = f"[{label}] 가상매매 '{new}' 단계" + (" 도달" if up else "로 내려감")
    if not up and old == READY:
        tail = ("실거래 전환 기준에서 벗어났습니다. "
                + ("실거래 잠금이 풀려 있습니다. 계속할지 직접 정하세요 (앱 설정 > 실거래 잠금)." if locked is False
                   else "실거래는 잠겨 있습니다. 기준을 다시 채우면 알려 드립니다."))
    else:
        tail = {"수익 전환": f"실거래는 아직 잠겨 있습니다. '안정' 단계({RULE_READY})를 채우면 실거래 전환 기준 충족으로 알려 드립니다."
                             if locked is not False else f"'안정' 단계({RULE_READY})를 채우면 알려 드립니다.",
                "준비": "수익 전환 조건(거래일 5일·10건·누적 플러스)을 다시 채우면 알려 드립니다."}[new]
    return f"{head}\n{body}\n{tail}"


def progress(r: dict) -> str:
    """실거래 전환 기준('안정')까지 무엇이 남았나. 다 채웠으면 ''."""
    if r["stage"] == READY:
        return ""
    left = []
    if r["days"] < 20:
        left.append(f"거래일 {r['days']}/20")
    if r["trades"] < 30:
        left.append(f"거래 {r['trades']}/30")
    if not (r["first_half_pct"] > 0 and r["second_half_pct"] > 0):
        left.append(f"앞뒤 절반 모두 플러스 (지금 앞 {r['first_half_pct']:+.2f}% / 뒤 {r['second_half_pct']:+.2f}%)")
    if r["mdd_pct"] > 3:
        left.append(f"최대 낙폭 3% 이하 (지금 {r['mdd_pct']:.2f}%)")
    if r.get("hold"):
        left.append(r["hold"])
    return "남은 조건: " + " · ".join(left) if left else ""


def text(label: str, r: dict) -> str:
    head = (f"[{label}] {r['stage']} · 거래일 {r['days']}일 · {r['trades']}건 · 수익률 {r['return_pct']:+.2f}% · "
            f"낙폭 {r['mdd_pct']:.2f}% ({r['since']}~)")
    if r["stage"] == READY:
        return head + "\n  실거래 전환 기준 충족"
    p = progress(r)
    c = r.get("cmp")
    return (head + (f"\n  {p}" if p else "")
            + (f"\n  같은 날 리플레이와 비교 {c['n']}일: 가상 {c['act'] * 100:+.2f}% vs 리플레이 {c['rep'] * 100:+.2f}% ({c['verdict']})" if c else ""))


def dumps(x) -> str:
    return json.dumps(x, ensure_ascii=False)
