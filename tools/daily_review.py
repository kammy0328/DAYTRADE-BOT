"""매일 점검용 요약: PC 의 data 폴더(로그·일지·매매 DB·자동 판단 표)를 읽어 한 장으로 정리한다.

    python tools/daily_review.py <data 폴더> [--days 10] [--json out.json]

읽는 것: bot.log*, journal/*.jsonl, daytrade*.sqlite3 (-wal 포함), wf_matrix_*.json, active_params_*.json, coin_*paper*.json
읽지 않는 것: vault.bin (API 키 금고). 이 파일은 절대 복사·출력하지 않는다.
결과는 숫자 요약뿐이며 원본 로그는 저장소에 넣지 않는다.
"""
from __future__ import annotations

import argparse
import collections
import json
import re
import shutil
import sqlite3
import sys
import tempfile
from pathlib import Path

SWITCH_MARGIN = 0.01          # backtest/auto_tune.py 와 같은 기준: 도전자가 1%p 넘게 앞서고 앞·뒤 절반 모두 뒤지지 않을 때만 교체
NUM = re.compile(r"[-+]?\d[\d,.:]*")


def _pct(x: float) -> str:
    return f"{x * 100:+.2f}%"


def log_summary(folder: Path, out: dict, p=print) -> None:
    # 수정 시각이 아니라 파일 이름(날짜)으로 정렬한다. 원격 기기에서 가져온 사본은 수정 시각이 모두
    # 가져온 시각으로 같아져, 시각 정렬이면 오늘 로그(bot.log)가 빠지고 옛 로그 3개만 읽혔다.
    # bot.log.YYYY-MM-DD 는 이름순이 날짜순이고, 이름 없는 bot.log(오늘)는 맨 뒤로 보낸다.
    files = sorted(folder.glob("bot.log*"), key=lambda f: (f.name == "bot.log", f.name))
    if not files:
        return p("로그 없음")
    lv = collections.Counter()
    msgs = {"ERROR": collections.Counter(), "WARNING": collections.Counter()}
    first = {}
    tb = 0
    versions, last_ts = [], ""
    for f in files[-3:]:
        for line in f.read_text(encoding="utf-8", errors="replace").splitlines():
            m = re.match(r"(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d),\d+ (\w+)\s+(\S+): (.*)", line)
            if not m:
                tb += line.startswith("Traceback")
                continue
            ts, level, src, msg = m.groups()
            last_ts = ts
            lv[level] += 1
            v = re.search(r"버전 (\d+\.\d+\.\d+)|v(\d+\.\d+\.\d+)", msg)
            if v and (v.group(1) or v.group(2)) not in versions:
                versions.append(v.group(1) or v.group(2))
            if level in msgs:
                key = f"{src}: {NUM.sub('#', msg)[:110]}"
                msgs[level][key] += 1
                first.setdefault(key, f"{ts} {msg[:160]}")
    p(f"## 로그 ({', '.join(f.name for f in files[-3:])}) 마지막 기록 {last_ts}")
    p(f"줄 수: {dict(lv)} · Traceback {tb}건 · 로그에 보이는 버전: {versions[-3:] or '없음'}")
    for level in ("ERROR", "WARNING"):
        if msgs[level]:
            p(f"### {level} 상위")
            for k, n in msgs[level].most_common(8):
                p(f"- {n}회 · {first[k]}")
    out["log"] = {"levels": dict(lv), "tracebacks": tb, "versions": versions, "last": last_ts,
                  "errors": msgs["ERROR"].most_common(8), "warnings": msgs["WARNING"].most_common(8)}


def journal_summary(folder: Path, days: int, out: dict, p=print) -> None:
    files = sorted((folder / "journal").glob("*.jsonl"))
    if not files:
        return
    p("\n## 매매 일지 (신호·필터)")
    out["journal"] = {}
    for f in files[-days * 4:]:
        kinds, blocks, locked, reg_n, auto = collections.Counter(), collections.Counter(), 0, 0, None
        near = collections.Counter()
        flow = collections.Counter()
        trading = False
        for line in f.open(encoding="utf-8", errors="replace"):
            try:
                r = json.loads(line)
            except ValueError:
                continue
            k = r.get("k")
            kinds[k] += 1
            if k == "phase":
                trading = r.get("to") in ("TRADING", "NO_NEW_ENTRY", "OPENING")
            elif k == "regime" and trading and r.get("enabled", True):
                reg_n += 1
                locked += bool(r.get("locked"))
            elif k == "signal":
                blocks[r.get("block") or "진입"] += 1
                fl = (r.get("f") or {}).get("flow")
                if fl and fl.get("fi") is not None:              # 신호 때 수급: 외국인+기관이 순매수였는지
                    flow["외인·기관 순매수" if fl["fi"] > 0 else "외인·기관 순매도"] += 1
            elif k == "near" and not r.get("block"):          # 필터는 통과했는데 전략 조건 하나가 모자랐던 봉
                near[r.get("miss")] += 1
            elif k == "auto":
                auto = {"pick": r.get("pick"), "trade": r.get("trade"), "days": r.get("days"), "ranking": r.get("ranking")}
        if kinds["bar"] + kinds["signal"] + kinds["regime"] == 0:
            continue
        share = locked / reg_n if reg_n else None
        p(f"- {f.stem}: 신호 {kinds['signal']}건 {dict(blocks.most_common(6))} · 시장 필터 잠김 {('%.0f%%' % (share * 100)) if share is not None else '-'}"
          + (f" · 자동 판단 {auto['pick']} ({auto['days']}일)" if auto else "")
          + (f" · 아깝게 놓침 {sum(near.values())}건 {dict(near.most_common())}" if near else "")
          + (f" · 신호 때 수급 {dict(flow)}" if flow else ""))
        if auto and auto.get("ranking"):
            p("  순위: " + ", ".join(f"{n} {v:+.2f}%" for n, v in auto["ranking"][:6]))
        out["journal"][f.stem] = {"signals": kinds["signal"], "blocks": dict(blocks), "lock_share": share, "auto": auto, "near": dict(near)}


def trades_summary(folder: Path, days: int, out: dict, p=print) -> None:
    out["trades"] = {}
    for db in sorted(folder.glob("daytrade*.sqlite3")):
        if "cache" in db.name:
            continue
        with tempfile.TemporaryDirectory() as tmp:                 # 읽기 전용 폴더일 수 있어 복사해서 연다 (-wal 포함)
            for ext in ("", "-wal", "-shm"):
                src = Path(str(db) + ext)
                if src.exists():
                    shutil.copy(src, Path(tmp) / src.name)
            try:
                con = sqlite3.connect(str(Path(tmp) / db.name))
                con.row_factory = sqlite3.Row
                rows = con.execute("SELECT day, mode, symbol, name, entry_time, exit_time, qty, entry_price, exit_price, net, costs, reason "
                                   "FROM trades ORDER BY day, exit_time").fetchall()
                kv = {r["key"]: r["value"] for r in con.execute("SELECT key, value FROM kv WHERE key LIKE '%saver' OR key LIKE '%user_halt%'")}
                con.close()
            except sqlite3.Error as e:
                p(f"\n## 매매 기록 {db.name}: 읽지 못함 ({e})")
                continue
        mk = "US" if "_us" in db.name else "KR"
        p(f"\n## 매매 기록 {mk} ({db.name}) 총 {len(rows)}건")
        by = collections.defaultdict(list)
        for r in rows:
            by[(r["mode"], r["day"])].append(r)
        recent = sorted(by)[-days * 2:]
        for mode, day in recent:
            rs = by[(mode, day)]
            net = sum(r["net"] for r in rs)
            why = collections.Counter(r["reason"] for r in rs)
            p(f"- {day} {mode}: {len(rs)}건 · 순익 {net:+,.2f} · 이익 {sum(r['net'] > 0 for r in rs)}건 · 사유 {dict(why)}")
        for mode in sorted({m for m, _ in by}):
            rs = [r for (m, _), v in by.items() if m == mode for r in v]
            net, wins = sum(r["net"] for r in rs), sum(r["net"] > 0 for r in rs)
            reasons = collections.defaultdict(lambda: [0, 0.0])
            for r in rs:
                reasons[r["reason"]][0] += 1
                reasons[r["reason"]][1] += r["net"]
            p(f"  {mode} 전체: {len(rs)}건 · 순익 {net:+,.2f} · 승률 {wins / len(rs) * 100:.0f}% · 사유별 "
              + ", ".join(f"{k} {n}건 {v:+,.0f}" for k, (n, v) in sorted(reasons.items(), key=lambda x: x[1][1])))
            out["trades"][f"{mk}:{mode}"] = {"n": len(rs), "net": net, "wins": wins, "days": len({d for (m, d) in by if m == mode}),
                                             "by_reason": {k: v for k, v in reasons.items()}}
        for k, v in kv.items():
            if k.endswith("saver"):
                try:
                    s = json.loads(v)
                    p(f"  모으기({k.split(':')[0]}): {'켜짐' if s.get('on') else '꺼짐'} · {s.get('name')} {s.get('shares')}주 · 넣은 돈 {s.get('invested', 0):,.0f}")
                except ValueError:
                    pass


def _live_trades(folder: Path) -> list[dict]:
    rows = []
    for db in sorted(folder.glob("daytrade*.sqlite3")):
        if "cache" in db.name:
            continue
        with tempfile.TemporaryDirectory() as tmp:
            for ext in ("", "-wal", "-shm"):
                src = Path(str(db) + ext)
                if src.exists():
                    shutil.copy(src, Path(tmp) / src.name)
            try:
                con = sqlite3.connect(str(Path(tmp) / db.name))
                con.row_factory = sqlite3.Row
                rows += [dict(r) | {"market": "US" if "_us" in db.name else "KR"} for r in
                         con.execute("SELECT symbol, name, entry_time, exit_time, qty, entry_price, exit_price, net, reason "
                                     "FROM trades WHERE mode='live' ORDER BY entry_time")]
                con.close()
            except sqlite3.Error:
                pass
    return rows


def fills_and_flow(folder: Path, out: dict, p=print) -> None:
    """실거래 체결 품질(신호가 대비 실제 매수가)과 수급(신호 때 외국인·기관 순매수 여부)별 결과."""
    from datetime import datetime
    trades = _live_trades(folder)
    if not trades:
        return
    sigs = []
    for f in sorted((folder / "journal").glob("*_live_*.jsonl")):
        for line in f.open(encoding="utf-8", errors="replace"):
            try:
                r = json.loads(line)
            except ValueError:
                continue
            if r.get("k") == "signal" and not r.get("block"):
                sigs.append((datetime.fromisoformat(r["t"]), r.get("s"), r.get("px"), (r.get("f") or {}).get("flow")))
    slips, by_flow = [], {"외인·기관 순매수": [], "외인·기관 순매도": [], "수급 모름": []}
    for t in trades:
        try:
            et = datetime.fromisoformat(t["entry_time"])
        except (TypeError, ValueError):
            continue
        cand = [x for x in sigs if x[1] == t["symbol"] and 0 <= (et - x[0]).total_seconds() <= 180]
        if not cand:
            continue
        sig = cand[-1]
        if sig[2]:
            slips.append((t["entry_price"] / sig[2] - 1) * 1e4)
        fl = sig[3]
        k = "수급 모름" if not fl or fl.get("fi") is None else ("외인·기관 순매수" if fl["fi"] > 0 else "외인·기관 순매도")
        by_flow[k].append(t["net"])
    p(f"\n## 실거래 체결·수급 (실거래 {len(trades)}건 중 신호와 짝지은 {len(slips)}건)")
    if slips:
        import statistics
        p(f"- 신호가 대비 매수 체결: 평균 {statistics.mean(slips):+.1f}bp · 중앙값 {statistics.median(slips):+.1f}bp (+ 면 비싸게 삼)")
    for k, v in by_flow.items():
        if v:
            p(f"- {k}: {len(v)}건 · 순익 합 {sum(v):+,.0f} · 이익 {sum(1 for x in v if x > 0)}건")
    n_known = len(by_flow["외인·기관 순매수"]) + len(by_flow["외인·기관 순매도"])
    p(f"  수급 판단은 수급을 아는 신호 30건부터 (지금 {n_known}건)")
    out["fills"] = {"slip_bp": slips, "by_flow": {k: [len(v), sum(v)] for k, v in by_flow.items()}, "flow_known": n_known}


def snap_outcomes(folder: Path, out: dict, p=print, horizon_min: int = 30) -> None:
    """2분마다 남긴 감시 종목 수급·호가 기록(snap)과 그 뒤 horizon_min 분 등락을 묶어 본다.
    수급·호가 필터를 실거래 신호 30건을 기다리지 않고 미리 가늠하는 자료 (매매 판단 아님)."""
    from bisect import bisect_left
    from datetime import datetime, timedelta
    groups: dict[str, dict[str, list]] = {"수급(외인+기관 / 거래량)": {}, "호가 차이": {}, "호가 잔량 쏠림": {}}
    n_snap = 0
    for f in sorted((folder / "journal").glob("*.jsonl")):
        snaps, bars = [], {}
        for line in f.open(encoding="utf-8", errors="replace"):
            try:
                r = json.loads(line)
            except ValueError:
                continue
            k = r.get("k")
            if k == "snap" and r.get("px"):
                snaps.append(r)
            elif k == "bar" and r.get("ts") and r.get("c"):
                bars.setdefault(r.get("s"), []).append((datetime.fromisoformat(r["ts"]), r["c"]))
        for v in bars.values():
            v.sort()
        for r in snaps:
            seq = bars.get(r["s"])
            if not seq:
                continue
            t = datetime.fromisoformat(r["t"]) + timedelta(minutes=horizon_min)
            i = bisect_left(seq, (t, -1e18))
            if i >= len(seq) or (seq[i][0] - t).total_seconds() > 300:
                continue
            ret = (seq[i][1] / r["px"] - 1) * 1e4
            n_snap += 1
            fi = r.get("fi_ratio")
            if fi is not None:
                b = "순매수 5%↑" if fi > 0.05 else ("순매도 5%↑" if fi < -0.05 else "중립")
                groups["수급(외인+기관 / 거래량)"].setdefault(b, []).append(ret)
            sp = r.get("spread_bp")
            if sp is not None:
                b = "10bp 미만" if sp < 10 else ("10~30bp" if sp <= 30 else "30bp 초과")
                groups["호가 차이"].setdefault(b, []).append(ret)
            im = r.get("imb")
            if im is not None:
                b = "매수 잔량 우위" if im > 0.3 else ("매도 잔량 우위" if im < -0.3 else "비슷")
                groups["호가 잔량 쏠림"].setdefault(b, []).append(ret)
    if not n_snap:
        return
    p(f"\n## 감시 종목 기록 → {horizon_min}분 뒤 등락 (기록 {n_snap}건, 참고용)")
    res = {}
    for g, d in groups.items():
        if not d:
            continue
        parts = []
        for b, v in sorted(d.items()):
            avg = sum(v) / len(v)
            up = sum(1 for x in v if x > 0) / len(v)
            parts.append(f"{b} {len(v)}건 평균 {avg:+.0f}bp 오름 {up:.0%}")
            res.setdefault(g, {})[b] = [len(v), round(avg, 1), round(up, 3)]
        p(f"- {g}: " + " · ".join(parts))
    p("  같은 종목이 여러 번 잡혀 건수가 부풀려져 있다. 쓸 만해 보이면 리플레이로 따로 검증한다")
    out["snaps"] = {"n": n_snap, "groups": res}


def matrix_summary(folder: Path, out: dict, p=print) -> None:
    out["matrix"] = {}
    for f in sorted(folder.glob("wf_matrix_*.json")):
        try:
            d = json.loads(f.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        mk = d.get("market", f.stem[-2:].upper())
        act = {}
        try:
            act = json.loads((folder / f"active_params_{mk.lower()}.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            pass
        pick = act.get("pick")
        rowsd = {}
        for name, per in (d.get("matrix") or {}).items():
            days = sorted(per)
            h = len(days) // 2
            tr = sum((d.get("detail", {}).get(name, {}).get(x, {}) or {}).get("trades", 0) for x in days)
            rowsd[name] = {"all": sum(per.values()), "a": sum(per[x] for x in days[:h]), "b": sum(per[x] for x in days[h:]),
                           "days": len(days), "trades": tr, "last5": sum(per[x] for x in days[-5:])}
        if not rowsd:
            continue
        if sum(r["trades"] for r in rowsd.values()) == 0 and next(iter(rowsd.values()))["days"] >= 5:
            p(f"\n!! 자동 판단 표 {mk}: 모든 전략이 0건 — 리플레이 자료가 잘못됐을 가능성이 큼 (지수·전일 종가·분봉 확인)")
            out.setdefault("alerts", []).append(f"{mk} 자동 판단 표 전부 0건")
        p(f"\n## 자동 판단 표 {mk} (v{d.get('v')}, {next(iter(rowsd.values()))['days']}일) · 지금 선택: {pick} · 만든 때 {act.get('generated_at')}")
        base = rowsd.get(pick)
        better = []
        for name, r in sorted(rowsd.items(), key=lambda x: -x[1]["all"]):
            flag = ""
            if base and name != pick and r["all"] - base["all"] > SWITCH_MARGIN and r["a"] >= base["a"] and r["b"] >= base["b"]:
                flag = "  ← 교체 기준 충족"
                better.append(name)
            p(f"- {name:<16} 전체 {_pct(r['all'])} · 앞 절반 {_pct(r['a'])} · 뒤 절반 {_pct(r['b'])} · 최근 5일 {_pct(r['last5'])} · {r['trades']}건"
              + ("  (선택)" if name == pick else flag))
        out["matrix"][mk] = {"pick": pick, "rows": rowsd, "better": better, "generated_at": act.get("generated_at")}


def coin_summary(folder: Path, out: dict, p=print) -> None:
    files = sorted(folder.glob("coin_*paper*.json"))
    if not files:
        return
    p("\n## 코인 페이퍼")
    out["coin"] = {}
    for f in files:
        try:
            s = json.loads(f.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        tr = s.get("trades") or []
        net = sum(t.get("net_krw", 0) for t in tr)
        p(f"- {f.stem}: {len(tr)}건 · 순익 {net:+,.0f}원 · 보유 {'있음' if s.get('pos') else '없음'} · 1회 금액 {s.get('notional', 0):,.0f}원")
        out["coin"][f.stem] = {"n": len(tr), "net": net, "pos": bool(s.get("pos"))}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("folder")
    ap.add_argument("--days", type=int, default=10)
    ap.add_argument("--json")
    a = ap.parse_args()
    folder = Path(a.folder)
    if not folder.is_dir():
        print("폴더가 없습니다:", folder)
        return 2
    out: dict = {}
    log_summary(folder, out)
    journal_summary(folder, a.days, out)
    trades_summary(folder, a.days, out)
    fills_and_flow(folder, out)
    snap_outcomes(folder, out)
    matrix_summary(folder, out)
    coin_summary(folder, out)
    if a.json:
        Path(a.json).write_text(json.dumps(out, ensure_ascii=False, indent=1, default=str), encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
