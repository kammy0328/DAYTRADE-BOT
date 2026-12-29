"""가상매매(페이퍼) 수익 단계 확인 — 매일 점검용, 읽기 전용.

사용: python -I tools/paper_progress.py <data 폴더> [--since 2026-12-23] [--json out.json]

시장별(국내 daytrade.sqlite3, 미국 daytrade_us.sqlite3)로 trades 의 mode='paper', day >= since 만 본다.
  수익률   = net 합 ÷ 가상 운용 금액 (kv 'paper:shadow_capital', 없으면 engine.PAPER_CAPITAL 기본값)
  최대 낙폭 = (가상 운용 금액 + 누적 net) 곡선의 고점 대비 최대 하락 비율 (거래 순서대로)
  단계:
    준비      : 아래 둘 다 아님
    수익 전환 : 거래일 5일 이상, 10건 이상, 누적 플러스
    안정      : 거래일 20일 이상, 30건 이상, 앞·뒤 절반(거래일 기준) 모두 플러스, 최대 낙폭 3% 이하
그 밖에 since 이후 mode='live' 주문(orders) 건수도 센다 (실거래 주문 감시).
출력에는 비율(%)과 건수만 넣는다 (금액은 넣지 않는다 — 공개 저장소 기록용).
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from pathlib import Path

DEFAULT_SINCE = "2026-12-23"
# engine.PAPER_CAPITAL 과 같은 값 (engine 을 import 하면 무거운 의존성이 딸려 와서 복사해 둔다; 테스트가 같은지 확인)
PAPER_CAPITAL = {"KR": 10_000_000.0, "US": 7_000.0}
DBS = {"KR": "daytrade.sqlite3", "US": "daytrade_us.sqlite3"}

STAGE_NONE, STAGE_PROFIT, STAGE_STABLE = "준비", "수익 전환", "안정"


def _connect_ro(path: Path) -> sqlite3.Connection:
    con = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    return con


def _capital(con: sqlite3.Connection, market: str) -> float:
    try:
        r = con.execute("SELECT value FROM kv WHERE key='paper:shadow_capital'").fetchone()
        cap = float(json.loads(r["value"])) if r else 0.0
    except (sqlite3.Error, TypeError, ValueError):
        cap = 0.0
    return cap if cap > 0 else PAPER_CAPITAL[market]


def evaluate(trades: list[tuple[str, float]], capital: float) -> dict:
    """trades: (day, net) 를 체결 순서대로. 비율·건수와 단계를 돌려준다."""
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
    stage = STAGE_NONE
    if len(days) >= 5 and n >= 10 and total > 0:
        stage = STAGE_PROFIT
    if len(days) >= 20 and n >= 30 and halves_ok and mdd <= 0.03:
        stage = STAGE_STABLE
    pct = lambda v: round(v / capital * 100, 2) if capital else 0.0
    return {"days": len(days), "trades": n, "return_pct": pct(total),
            "first_half_pct": pct(first), "second_half_pct": pct(second),
            "mdd_pct": round(mdd * 100, 2), "stage": stage,
            "first_day": days[0] if days else None, "last_day": days[-1] if days else None}


def start_day(con: sqlite3.Connection, since: str) -> str:
    """성적을 세기 시작하는 날 (execution/paper_stage.start_day 와 같음): 가상 체결 방식이 바뀌면 그 뒤로 새로 센다."""
    try:
        r = con.execute("SELECT value FROM kv WHERE key='paper:fill_model'").fetchone()
        s = str((json.loads(r["value"]) or {}).get("since") or "") if r else ""
    except (sqlite3.Error, TypeError, ValueError, AttributeError):
        s = ""
    return max(since, s)


def compare(data: Path, market: str) -> dict | None:
    """가상(페이퍼) vs 같은 날 리플레이, 최근 20일 합계 (%). 앱이 shadow_compare_<시장>.json 에 남긴 것."""
    try:
        rows = [r for r in json.loads((data / f"shadow_compare_{market.lower()}.json").read_text(encoding="utf-8"))["rows"]
                if r["who"] == "paper"][-20:]
    except (OSError, ValueError, KeyError, TypeError):
        return None
    if not rows:
        return None
    return {"n": len(rows), "act_pct": round(sum(r["act"] for r in rows) * 100, 2),
            "rep_pct": round(sum(r["rep"] for r in rows) * 100, 2)}


def check_market(data: Path, market: str, since: str) -> dict:
    path = data / DBS[market]
    if not path.exists():
        return {"market": market, "error": "DB 없음"}
    con = _connect_ro(path)
    try:
        since = start_day(con, since)
        rows = con.execute("SELECT day, net FROM trades WHERE mode='paper' AND day >= ? "
                           "ORDER BY day, COALESCE(exit_time, ''), id", (since,)).fetchall()
        cap = _capital(con, market)
        live = con.execute("SELECT COUNT(*) FROM orders WHERE mode='live' AND day >= ?", (since,)).fetchone()[0]
    finally:
        con.close()
    out = evaluate([(r["day"], float(r["net"] or 0)) for r in rows], cap)
    out.update(market=market, live_orders=int(live), since=since)
    c = compare(data, market)
    if c:
        out["compare"] = c
        if out["stage"] == STAGE_STABLE and c["n"] >= 10 and c["rep_pct"] <= 0:      # 앱과 같은 보류 (paper_stage.gate)
            out["stage"], out["hold"] = STAGE_PROFIT, "같은 날 리플레이 합계가 플러스가 아니라 보류"
    return out


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("data")
    ap.add_argument("--since", default=DEFAULT_SINCE)
    ap.add_argument("--json")
    a = ap.parse_args(argv)
    res = [check_market(Path(a.data), m, a.since) for m in ("KR", "US")]
    for r in res:
        if "error" in r:
            print(f"{r['market']}: {r['error']}")
            continue
        print(f"{r['market']}: 단계 {r['stage']} | 거래일 {r['days']} · {r['trades']}건 | 수익률 {r['return_pct']:+.2f}% "
              f"(앞 {r['first_half_pct']:+.2f}% / 뒤 {r['second_half_pct']:+.2f}%) | 최대 낙폭 {r['mdd_pct']:.2f}% "
              f"| 실거래 주문 {r['live_orders']}건 | {r['since']}~")
        if r.get("compare"):
            c = r["compare"]
            print(f"   같은 날 리플레이와 비교 {c['n']}일: 가상 {c['act_pct']:+.2f}% vs 리플레이 {c['rep_pct']:+.2f}%"
                  + (f" · {r['hold']}" if r.get("hold") else ""))
    if a.json:
        Path(a.json).write_text(json.dumps({"since": a.since, "markets": res}, ensure_ascii=False, indent=2), encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
