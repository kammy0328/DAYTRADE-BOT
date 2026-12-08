"""알고리즘 개선용 정리: 페이퍼 vs 실거래 비교, 미국 주식 양도소득(올해), 지난 거래 다시 보기.

모두 이미 쌓인 기록(매매 DB·연구 일지)만 읽는다. 매매 판단에는 쓰지 않는다 (성적 감속은 engine 이 따로 판단).
"""
from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

MATCH_S = 300                   # 같은 종목을 5분 안에 샀으면 같은 신호로 본 거래
US_TAX_DEDUCT = 2_500_000.0     # 해외주식 양도소득 기본공제 (연)
US_TAX_RATE = 0.22              # 양도세 20% + 지방소득세 2%


def _t(iso: str | None) -> float | None:
    try:
        return datetime.fromisoformat(iso).timestamp() if iso else None
    except (TypeError, ValueError):
        return None


def _ret(r: dict) -> float:
    base = float(r.get("entry_price") or 0) * float(r.get("qty") or 0)
    return float(r.get("net") or 0) / base if base > 0 else 0.0


def compare_day(live: list[dict], paper: list[dict]) -> dict:
    """하루치 실거래·페이퍼 거래를 맞춰 본다. 운용 금액이 달라 수량이 달라도 비교되게 수익률·가격으로 본다."""
    used: set[int] = set()
    pairs = []
    live_only = []
    for a in sorted(live, key=lambda r: r.get("entry_time") or ""):
        ta = _t(a.get("entry_time"))
        best, gap = None, MATCH_S + 1
        for i, b in enumerate(paper):
            if i in used or b.get("symbol") != a.get("symbol"):
                continue
            tb = _t(b.get("entry_time"))
            if ta is None or tb is None:
                continue
            d = abs(ta - tb)
            if d <= MATCH_S and d < gap:
                best, gap = i, d
        if best is None:
            live_only.append(a.get("name") or a.get("symbol"))
        else:
            used.add(best)
            pairs.append((a, paper[best]))
    paper_only = [b.get("name") or b.get("symbol") for i, b in enumerate(paper) if i not in used]

    def avg(xs):
        return sum(xs) / len(xs) if xs else None
    entry = [(float(a["entry_price"]) / float(b["entry_price"]) - 1) * 1e4 for a, b in pairs if b.get("entry_price")]
    exit_ = [(float(b["exit_price"]) / float(a["exit_price"]) - 1) * 1e4 for a, b in pairs if a.get("exit_price")]
    gap = [_ret(a) - _ret(b) for a, b in pairs]
    return {"live_n": len(live), "paper_n": len(paper), "matched": len(pairs),
            "live_only": live_only, "paper_only": paper_only,
            "entry_bps": avg(entry),   # + 면 실거래가 더 비싸게 샀다
            "exit_bps": avg(exit_),    # + 면 실거래가 더 싸게 팔았다
            "ret_gap": avg(gap),       # 같은 거래의 수익률 차이 (실거래 - 페이퍼)
            "live_ret": sum(_ret(a) for a in live), "paper_ret": sum(_ret(b) for b in paper)}


def compare_recent(db, days: int = 20) -> list[dict]:
    """한 시장의 최근 거래일별 비교 (실거래와 페이퍼가 같은 DB 에 모드만 달리 저장된다)."""
    rows = db._query("""SELECT day, mode, symbol, name, entry_time, exit_time, qty, entry_price, exit_price, net
                        FROM trades WHERE mode IN ('live','paper') AND day IN
                        (SELECT DISTINCT day FROM trades WHERE mode IN ('live','paper') ORDER BY day DESC LIMIT ?)""", (days,))
    by: dict[str, dict[str, list]] = {}
    for r in rows:
        by.setdefault(r["day"], {"live": [], "paper": []})[r["mode"]].append(r)
    out = []
    for day in sorted(by, reverse=True):
        d = by[day]                    # 한쪽만 거래한 날도 남긴다 (놓친 거래가 어느 쪽인지가 중요)
        out.append({"day": day, **compare_day(d["live"], d["paper"])})
    return out


def compare_summary(days: list[dict]) -> dict | None:
    """최근 비교를 한 줄로: 같은 거래 수, 평균 가격 차이, 한쪽만 한 거래."""
    both = [d for d in days if d["live_n"] or d["paper_n"]]
    if not both:
        return None
    m = sum(d["matched"] for d in both)

    def wavg(k):
        xs = [(d[k], d["matched"]) for d in both if d[k] is not None and d["matched"]]
        n = sum(w for _, w in xs)
        return sum(v * w for v, w in xs) / n if n else None
    return {"days": len(both), "matched": m, "live_n": sum(d["live_n"] for d in both),
            "paper_n": sum(d["paper_n"] for d in both),
            "live_only": sum(len(d["live_only"]) for d in both), "paper_only": sum(len(d["paper_only"]) for d in both),
            "entry_bps": wavg("entry_bps"), "exit_bps": wavg("exit_bps"), "ret_gap": wavg("ret_gap"),
            "live_ret": sum(d["live_ret"] for d in both), "paper_ret": sum(d["paper_ret"] for d in both)}


def us_tax(db, year: int, fx_now: float | None) -> dict:
    """올해 봇 실거래로 생긴 미국 주식 양도차익 (원화, 거래일 환율). 직접 판 종목은 알 수 없어 빠진다."""
    rows = db._query("SELECT day, net FROM trades WHERE mode='live' AND day>=? AND day<=?",
                     (f"{year}-01-01", f"{year}-12-31"))
    fxs = {}
    for r in db._query("SELECT key, value FROM kv WHERE key LIKE ?", (f"fx:{year}-%",)):
        try:
            fxs[r["key"][3:]] = float(json.loads(r["value"]))
        except (TypeError, ValueError):
            pass
    gain_usd = gain = 0.0
    missing = 0
    for r in rows:
        fx = fxs.get(r["day"]) or fx_now
        if not fx:
            missing += 1
            continue
        if r["day"] not in fxs:
            missing += 1
        gain_usd += float(r["net"] or 0)
        gain += float(r["net"] or 0) * fx
    taxable = max(0.0, gain - US_TAX_DEDUCT)
    return {"year": year, "gain": gain, "gain_usd": gain_usd, "trades": len(rows), "deduct": US_TAX_DEDUCT,
            "left": max(0.0, US_TAX_DEDUCT - max(0.0, gain)), "tax": taxable * US_TAX_RATE, "rate": US_TAX_RATE,
            "fx_estimated": missing}


def _journal(path: Path) -> list[dict]:
    out = []
    try:
        with open(path, encoding="utf-8") as f:
            for line in f:
                try:
                    out.append(json.loads(line))
                except ValueError:
                    pass
    except OSError:
        pass
    return out


def read_trade(journal_dir: Path, market: str, mode: str, trade: dict, cached_bars=None) -> dict:
    """지난 거래 하나: 그날 1분봉(일지에 남긴 것), 매수·매도 위치, 신호와 주문 기록, 보유 중 최대 이익·손실."""
    day, sym = trade["day"], trade["symbol"]
    recs = [r for r in _journal(Path(journal_dir) / f"{market.lower()}_{mode}_{day}.jsonl") if r.get("s") == sym]
    bars = {}
    for r in recs:
        if r.get("k") == "bar" and r.get("ts"):
            bars[r["ts"]] = {"t": r["ts"], "o": r["o"], "h": r["h"], "l": r["l"], "c": r["c"], "v": r.get("v"),
                             "vwap": r.get("vwap")}
    src = "journal"
    if not bars and cached_bars:
        for b in cached_bars:
            bars[b["ts"]] = {"t": b["ts"], "o": b["o"], "h": b["h"], "l": b["l"], "c": b["c"], "v": b.get("v"), "vwap": None}
        src = "cache"
    bars_l = [bars[k] for k in sorted(bars)]
    te, tx = _t(trade.get("entry_time")), _t(trade.get("exit_time"))
    hold = [b for b in bars_l if te is not None and tx is not None and te - 60 <= (_t(b["t"]) or 0) <= tx]
    ep = float(trade.get("entry_price") or 0)
    mfe = (max(b["h"] for b in hold) / ep - 1) if hold and ep else None
    mae = (min(b["l"] for b in hold) / ep - 1) if hold and ep else None
    near = []
    for r in recs:
        k = r.get("k")
        tr = _t(r.get("t"))
        if k not in ("signal", "entry", "exit", "fill", "skip") or tr is None or te is None:
            continue
        if te - 15 * 60 <= tr <= (tx or te) + 60:
            near.append({"t": r["t"], "k": k, **{x: r.get(x) for x in ("why", "block", "reason", "px", "purpose", "qty", "ticks", "otype")
                                                   if r.get(x) is not None}})
    return {"trade": trade, "bars": bars_l, "src": src if bars_l else None, "mfe": mfe, "mae": mae, "events": near[-30:]}


# ---------------------------------------------------------------------- 손절 사후 분석
STOP_REASONS = ("STOP_LOSS", "CATASTROPHE")
AFTER_MIN = 60                  # 손절 뒤 이만큼(분) 가격을 본다


def stop_followup_day(rows: list[dict], journal_file: Path) -> list[dict]:
    """그날 손절한 거래마다 손절 뒤 60분 가격: 매수가를 다시 넘었나, 더 떨어졌나 (일지의 1분봉으로)."""
    stops = [r for r in rows if r.get("reason") in STOP_REASONS]
    if not stops:
        return []
    want = {r["symbol"] for r in stops}
    bars: dict[str, list] = {}
    for r in _journal(journal_file):
        if r.get("k") == "bar" and r.get("s") in want and r.get("ts"):
            t = _t(r["ts"])
            if t is not None:
                bars.setdefault(r["s"], []).append((t, float(r["h"]), float(r["l"]), float(r["c"])))
    out = []
    for r in stops:
        tx, ep, xp = _t(r.get("exit_time")), float(r.get("entry_price") or 0), float(r.get("exit_price") or 0)
        after = [b for b in bars.get(r["symbol"], []) if tx is not None and tx <= b[0] < tx + AFTER_MIN * 60]   # 손절 다음 봉부터
        if not after or not ep or not xp:
            continue
        hi, lo = max(b[1] for b in after), min(b[2] for b in after)
        back = next((b[0] for b in sorted(after) if b[1] >= ep), None)
        out.append({"day": r.get("day"), "symbol": r["symbol"], "name": r.get("name"), "mode": r.get("mode"),
                    "exit_time": r.get("exit_time"), "entry": ep, "exit": xp,
                    "recovered": back is not None,                      # 60분 안에 매수가를 다시 넘음 (너무 일찍 손절했을 수 있음)
                    "mins_to_back": round((back - tx) / 60) if back is not None else None,
                    "up_after": hi / xp - 1, "down_after": lo / xp - 1, "close_after": after[-1][3] / xp - 1})
    return out


def stop_summary(recs: list[dict]) -> dict | None:
    if not recs:
        return None
    n = len(recs)

    def avg(k):
        return sum(r[k] for r in recs) / n
    rec = sum(1 for r in recs if r["recovered"])
    return {"n": n, "recovered": rec, "recovered_pct": rec / n, "up_after": avg("up_after"), "down_after": avg("down_after"),
            "close_after": avg("close_after"),
            "hint": ("손절 뒤 매수가를 다시 넘은 경우가 절반이 넘습니다. 손절 폭이 좁을 수 있어 후보로 시험해 볼 만합니다"
                     if n >= 8 and rec / n > 0.5 else
                     "손절 뒤 대부분 더 내려가거나 회복하지 못했습니다. 손절 폭은 맞는 편입니다"
                     if n >= 8 and rec / n < 0.25 else "")}


# ---------------------------------------------------------------------- 시간대·요일별 성적
def time_table(db, market: str, days: int = 60) -> dict:
    """진입 시각(현지 30분 단위)·요일별 거래 수·승률·평균 수익률 (실거래·페이퍼 따로)."""
    from core.market import MARKETS
    tz = MARKETS[market].tz
    rows = db._query("""SELECT mode, entry_time, entry_price, qty, net FROM trades WHERE mode IN ('live','paper') AND day IN
                        (SELECT DISTINCT day FROM trades WHERE mode IN ('live','paper') ORDER BY day DESC LIMIT ?)""", (days,))
    hours: dict = {}
    wds: dict = {}
    for r in rows:
        try:
            t = datetime.fromisoformat(r["entry_time"]).astimezone(tz)
        except (TypeError, ValueError):
            continue
        b = f"{t.hour:02d}:{0 if t.minute < 30 else 30:02d}"
        ret = _ret(r)
        for table, key in ((hours, b), (wds, "월화수목금토일"[t.weekday()])):
            c = table.setdefault(key, {}).setdefault(r["mode"], {"n": 0, "win": 0, "sum": 0.0})
            c["n"] += 1
            c["win"] += 1 if (r["net"] or 0) > 0 else 0
            c["sum"] += ret

    def rows_of(table, order):
        out = []
        for k in order:
            if k not in table:
                continue
            row = {"k": k}
            for m in ("live", "paper"):
                c = table[k].get(m)
                row[m] = {"n": c["n"], "win": c["win"] / c["n"], "avg": c["sum"] / c["n"], "sum": c["sum"]} if c else None
            out.append(row)
        return out
    return {"hours": rows_of(hours, sorted(hours)), "weekdays": rows_of(wds, list("월화수목금")), "days": days}


# ---------------------------------------------------------------------- 자주 진 종목
BLOCK_LOOKBACK = 20      # 거래일
BLOCK_MIN_TRADES = 3
BLOCK_MAX_WINRATE = 1 / 3
BLOCK_MAX_RET = -0.02    # 거래당 수익률 합계
BLOCK_DAYS = 14          # 달력 기준 (약 10거래일)


def losing_symbols(db) -> dict[str, dict]:
    """최근 20거래일 실거래+페이퍼에서 3회 이상 거래, 승률 1/3 이하, 수익률 합 -2% 이하인 종목."""
    rows = db._query("""SELECT symbol, name, net, entry_price, qty FROM trades WHERE mode IN ('live','paper') AND day IN
                        (SELECT DISTINCT day FROM trades WHERE mode IN ('live','paper') ORDER BY day DESC LIMIT ?)""",
                     (BLOCK_LOOKBACK,))
    agg: dict[str, dict] = {}
    for r in rows:
        a = agg.setdefault(r["symbol"], {"name": r.get("name") or r["symbol"], "n": 0, "win": 0, "ret": 0.0})
        a["n"] += 1
        a["win"] += 1 if (r["net"] or 0) > 0 else 0
        a["ret"] += _ret(r)
    return {s: a for s, a in agg.items()
            if a["n"] >= BLOCK_MIN_TRADES and a["win"] / a["n"] <= BLOCK_MAX_WINRATE and a["ret"] <= BLOCK_MAX_RET}


# ---------------------------------------------------------------------- 시세 데이터 품질
def bar_gaps(journal_file: Path, trades: list[dict]) -> dict:
    """보유 중(매수 10분 전 ~ 매도)에 1분봉이 빈 분 수. 보유 종목은 거래가 많아 빈칸이면 시세가 끊겼을 가능성이 크다."""
    want: dict[str, list] = {}
    for t in trades:
        a, b = _t(t.get("entry_time")), _t(t.get("exit_time"))
        if a and b and b > a:
            want.setdefault(t["symbol"], []).append((a - 600, b))
    if not want:
        return {"checked": 0, "missing": 0, "symbols": []}
    seen: dict[str, set] = {}
    for r in _journal(journal_file):
        if r.get("k") == "bar" and r.get("s") in want and r.get("ts"):
            t = _t(r["ts"])
            if t is not None:
                seen.setdefault(r["s"], set()).add(int(t // 60))
    checked = missing = 0
    bad = []
    for sym, wins in want.items():
        mins = set()
        for a, b in wins:
            mins |= set(range(int(a // 60) + 1, int(b // 60)))
        have = seen.get(sym, set())
        if not have:
            continue                         # 그 종목 분봉을 일지에 안 남긴 경우 (판단 불가)
        lo, hi = min(have), max(have)
        mins = {m for m in mins if lo <= m <= hi}
        miss = len(mins - have)
        checked += len(mins)
        missing += miss
        if miss:
            bad.append({"symbol": sym, "missing": miss})
    return {"checked": checked, "missing": missing, "symbols": sorted(bad, key=lambda x: -x["missing"])[:5]}


# ---------------------------------------------------------------------- 시간대별 체결 품질
STRICT_MIN_N = 8          # 최근 20거래일 그 시간대 실거래 매수 체결이 이만큼 이상이고
STRICT_TICKS = 2.0        # 판단 가격보다 평균 이만큼(틱) 이상 불리하면 그 시간대는 진입 조건을 좁힌다


def entry_slip_day(journal_file: Path, tz) -> dict[str, list]:
    """그날 실거래 매수 체결의 불리함(틱)을 현지 30분 단위로: {"09:00": [건수, 틱 합]}."""
    out: dict[str, list] = {}
    try:
        fh = open(journal_file, encoding="utf-8")
    except OSError:
        return out
    with fh:
        for line in fh:
            if '"k": "fill"' not in line or '"ENTRY"' not in line:
                continue
            try:
                r = json.loads(line)
                t = datetime.fromisoformat(r["t"]).astimezone(tz)
                ticks = float(r["ticks"])
            except (ValueError, KeyError, TypeError):
                continue
            b = f"{t.hour:02d}:{0 if t.minute < 30 else 30:02d}"
            c = out.setdefault(b, [0, 0.0])
            c[0] += 1
            c[1] += ticks
    return out


def strict_buckets(days: dict[str, dict], last_n: int = 20) -> tuple[list[str], dict]:
    """최근 n거래일 합계로 체결이 나쁜 시간대 목록과 시간대별 평균."""
    agg: dict[str, list] = {}
    for d in sorted(days)[-last_n:]:
        for b, (n, s) in days[d].items():
            a = agg.setdefault(b, [0, 0.0])
            a[0] += n
            a[1] += s
    stats = {b: {"n": n, "avg": s / n} for b, (n, s) in agg.items() if n}
    return sorted(b for b, v in stats.items() if v["n"] >= STRICT_MIN_N and v["avg"] >= STRICT_TICKS), stats


# ---------------------------------------------------------------------- 놓친 신호 사후 확인
MISSED_GAP_S = 15 * 60          # 같은 종목 신호는 15분에 한 번만 센다


def missed_day(journal_file: Path, day: str) -> list[dict]:
    """그날 매수 신호가 났지만 조건(거래량 부족·시장 잠금 등)에 막힌 것마다 신호 뒤 60분 가격.
    '목표 먼저'는 신호가 + 손절폭 1.5배에 손절 힌트보다 먼저 닿았는지 (대략의 성패, 비용 빼기 전)."""
    rows = _journal(journal_file)
    sigs, last_at = [], {}
    for r in rows:
        if r.get("k") != "signal" or not r.get("block") or not r.get("px"):
            continue
        t = _t(r.get("t"))
        if t is None or t - last_at.get(r["s"], -1e18) < MISSED_GAP_S:
            continue
        last_at[r["s"]] = t
        sigs.append((t, r))
    if not sigs:
        return []
    want = {r["s"] for _, r in sigs}
    bars: dict[str, list] = {}
    for r in rows:
        if r.get("k") == "bar" and r.get("s") in want and r.get("ts"):
            t = _t(r["ts"])
            if t is not None:
                bars.setdefault(r["s"], []).append((t, float(r["h"]), float(r["l"]), float(r["c"])))
    out = []
    for t, r in sigs:
        after = sorted(b for b in bars.get(r["s"], []) if t <= b[0] < t + AFTER_MIN * 60)
        px = float(r["px"])
        if not after or px <= 0:
            continue
        stop = float(r.get("stop_hint") or px * 0.99)
        risk = max(px - stop, px * 0.002)
        target = px + 1.5 * risk
        first = None
        for b in after:
            if b[2] <= stop:
                first = "stop"
                break
            if b[1] >= target:
                first = "target"
                break
        out.append({"day": day, "symbol": r["s"], "name": r.get("name") or r["s"], "t": r.get("t"),
                    "block": str(r["block"]).split(":")[0].strip(), "px": px,
                    "up_after": max(b[1] for b in after) / px - 1, "down_after": min(b[2] for b in after) / px - 1,
                    "close_after": after[-1][3] / px - 1, "first": first})
    return out


def missed_summary(recs: list[dict]) -> dict | None:
    """막힌 이유별: 몇 번, 60분 뒤 평균, 목표 먼저 비율. 많이 막는데 막힌 쪽이 자꾸 오르면 기준이 빡빡하다는 뜻."""
    if not recs:
        return None
    by: dict[str, list] = {}
    for r in recs:
        by.setdefault(r["block"], []).append(r)
    rows = []
    for k, v in sorted(by.items(), key=lambda kv: -len(kv[1])):
        n = len(v)
        tg = sum(1 for x in v if x["first"] == "target")
        st = sum(1 for x in v if x["first"] == "stop")
        rows.append({"block": k, "n": n, "close_after": sum(x["close_after"] for x in v) / n,
                     "target_first": tg, "stop_first": st,
                     "hint": ("막힌 신호가 목표에 먼저 닿은 경우가 손절보다 많습니다. 이 조건을 낮춘 후보를 검증해 볼 만합니다"
                              if n >= 8 and tg > st * 1.5 else
                              "막힌 신호 대부분이 손절에 먼저 닿았습니다. 이 조건이 손실을 막고 있습니다"
                              if n >= 8 and st > tg * 1.5 else "")})
    return {"n": len(recs), "days": len({r["day"] for r in recs}), "rows": rows}


def day_blocks(journal_file: Path) -> dict:
    """하루 동안: 신호 수·막힌 이유 상위, 시장 잠금 시간(분, 매매 시간 중), 감시 후보가 걸린 이유 상위."""
    sig, blk, snap, lock_min, ph = 0, {}, {}, 0, ""
    for r in _journal(journal_file):
        k = r.get("k")
        if k == "phase":
            ph = r.get("to") or ""
        if k == "signal":
            sig += 0 if r.get("qty0") else 1            # 수량 0 기록은 같은 신호의 두 번째 줄
            if r.get("block"):
                b = str(r["block"]).split(":")[0].strip()
                blk[b] = blk.get(b, 0) + 1
        elif k == "snap" and r.get("block"):
            b = str(r["block"]).split(":")[0].strip()
            snap[b] = snap.get(b, 0) + 1
        elif k == "regime" and r.get("locked") and ph in ("TRADING", "NO_NEW_ENTRY"):
            lock_min += 1                       # 매분 기록
    top = lambda d: sorted(d.items(), key=lambda kv: -kv[1])[:3]     # noqa: E731
    return {"signals": sig, "blocked": sum(blk.values()), "block_top": top(blk), "snap_top": top(snap), "lock_min": lock_min}
