"""공개 데이터로 최근 약 20거래일 리플레이: 토스 API 키 없이 설정을 비교한다 (매일 점검용).

    python tools/public_backtest.py fetch --out DIR [--top 150] [--limit N]      # 야후 1분봉(최근 30일만 제공)·네이버 일봉·나스닥 목록
    python tools/public_backtest.py run KR|US configs.json out.json --out DIR    # configs.json: {"이름": {"strategy.vol_mult": 4.0, ...}}

- 실제 앱과 같은 엔진 코드(backtest.market_replay)를 쓴다. 다만 공개 1분봉은 토스 체결 데이터와 종목 구성이 조금 달라
  결과가 PC 의 자동 판단 표(wf_matrix_*.json)와 어긋날 수 있다. 둘이 같은 방향일 때만 바꾼다.
- 한 설정에 2~3분, 메모리 약 2.5GB. 동시에 두 개 넘게 돌리지 않는다.
- 결과에는 전체·앞 절반·뒤 절반 수익률이 함께 나온다 (교체 기준: 1%p 넘게 앞서고 두 절반 모두 뒤지지 않을 것).
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import pickle
import ssl
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
H = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}
Y = "https://query1.finance.yahoo.com/v8/finance/chart/"
INVERSE = {"KR": {"114800": ("114800.KS", "KODEX 인버스")}, "US": {}}
stats = {"ok": 0, "fail": 0, "429": 0}


async def get(s, url, tries=4):
    for i in range(tries):
        try:
            async with s.get(url, headers=H) as r:
                if r.status == 200:
                    stats["ok"] += 1
                    return await r.json(content_type=None)
                if r.status == 429:
                    stats["429"] += 1
                    await asyncio.sleep(5 * (i + 1))
                    continue
        except Exception:  # noqa: BLE001
            pass
        await asyncio.sleep(1 + i)
    stats["fail"] += 1
    return None


def yrows(d):
    try:
        r = d["chart"]["result"][0]
        q = r["indicators"]["quote"][0]
    except (TypeError, KeyError, IndexError):
        return []
    out = []
    for i, t in enumerate(r.get("timestamp") or []):
        o, h, l, c, v = (q[k][i] for k in ("open", "high", "low", "close", "volume"))
        if c is not None and o is not None:
            out.append([t, o, h, l, c, v or 0])
    return out


async def fetch(out: Path, top: int, limit: int | None) -> None:
    import aiohttp
    end = datetime.now(timezone.utc)
    start = end - timedelta(days=28)
    since = start.strftime("%Y%m%d")
    windows = []
    t = start
    while t < end:
        windows.append((int(t.timestamp()), int(min(t + timedelta(days=7), end).timestamp())))
        t += timedelta(days=7)
    ctx = ssl.create_default_context(cafile=os.environ.get("SSL_CERT_FILE") or None)
    sem = asyncio.Semaphore(4)
    for d in ("kr/min", "us/min"):
        (out / d).mkdir(parents=True, exist_ok=True)

    async def y1m(s, ysym, path):
        if path.exists():
            return
        rows = []
        async with sem:
            for p1, p2 in windows:
                rows += yrows(await get(s, f"{Y}{ysym}?interval=1m&period1={p1}&period2={p2}"))
                await asyncio.sleep(0.15)
        path.write_text(json.dumps(sorted({r[0]: r for r in rows}.values())))

    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=40), trust_env=True,
                                     connector=aiohttp.TCPConnector(ssl=ctx, limit=8)) as s:
        # ---- 국내: 네이버 종목 목록·일봉 → 날짜별 거래대금 상위 → 야후 1분봉
        stocks = {}
        for mkt in ("KOSPI", "KOSDAQ"):
            page = 1
            while True:
                d = await get(s, f"https://m.stock.naver.com/api/stocks/marketValue/{mkt}?page={page}&pageSize=100")
                if not d or not d.get("stocks"):
                    break
                for x in d["stocks"]:
                    stocks[x["itemCode"]] = {"name": x["stockName"], "market": mkt, "end": x.get("stockEndType")}
                if page * 100 >= d["totalCount"]:
                    break
                page += 1
        (out / "kr/stocks.json").write_text(json.dumps(stocks, ensure_ascii=False))
        cands = [c for c, v in stocks.items() if v["end"] == "stock" and c[-1] == "0" and "스팩" not in v["name"]]
        if limit:
            cands = cands[:limit * 4]
        daily = {}

        async def fd(c):
            async with sem:
                d = await get(s, f"https://api.stock.naver.com/chart/domestic/item/{c}/day?startDateTime={(start - timedelta(days=14)).strftime('%Y%m%d')}"
                                 f"&endDateTime={end.strftime('%Y%m%d')}")
                if d:
                    daily[c] = d
        await asyncio.gather(*(fd(c) for c in cands))
        (out / "kr/daily.json").write_text(json.dumps(daily))
        days = sorted({r["localDate"] for rows in daily.values() for r in rows if r["localDate"] >= since})
        uni = {}
        for d in days:
            vals = sorted(((r["closePrice"] * r["accumulatedTradingVolume"], c) for c, rows in daily.items()
                           for r in rows if r["localDate"] == d), reverse=True)
            uni[d] = [c for _, c in vals[:limit or top]]
        (out / "kr/universe.json").write_text(json.dumps(uni))
        need = sorted(set(sum(uni.values(), [])))
        print("국내", len(days), "일 ·", len(need), "종목", flush=True)
        tasks = [y1m(s, f"{c}.{'KS' if stocks[c]['market'] == 'KOSPI' else 'KQ'}", out / f"kr/min/{c}.json") for c in need]
        tasks += [y1m(s, "^KS11", out / "kr/min/KOSPI.json"), y1m(s, "^KQ11", out / "kr/min/KOSDAQ.json")]
        tasks += [y1m(s, y, out / f"kr/min/{c}.json") for c, (y, _) in INVERSE["KR"].items()]
        await asyncio.gather(*tasks)
        extra = {}
        for name, y in [("KOSPI", "^KS11"), ("KOSDAQ", "^KQ11")] + [(c, y) for c, (y, _) in INVERSE["KR"].items()]:
            extra[name] = yrows(await get(s, f"{Y}{y}?interval=1d&range=3mo"))
        (out / "kr/extra_daily.json").write_text(json.dumps(extra))
        # ---- 미국: 나스닥 종목 목록 → 야후 일봉 → 날짜별 거래대금 상위 → 야후 1분봉
        d = await get(s, "https://api.nasdaq.com/api/screener/stocks?tableonly=true&limit=10000&download=true")
        rows = (d or {}).get("data", {}).get("rows") or []

        def num(x):
            try:
                return float(str(x).replace("$", "").replace(",", ""))
            except ValueError:
                return 0.0
        bad = ("Warrant", "Right", " Unit", "Preferred", "Depositary Shares Each", "Notes due", "% ")
        pool = sorted(((num(r["lastsale"]) * num(r["volume"]), r["symbol"].strip(), r["name"]) for r in rows
                       if r["symbol"].strip().isalpha() and not any(b in r["name"] for b in bad) and num(r["lastsale"]) >= 3), reverse=True)
        pool = pool[:(limit * 4 if limit else 700)]
        names = {sym: n for _, sym, n in pool}
        (out / "us/names.json").write_text(json.dumps(names))
        udaily = {}

        async def ud(sym):
            async with sem:
                dd = await get(s, f"{Y}{sym}?interval=1d&range=3mo")
                if dd:
                    udaily[sym] = yrows(dd)
                await asyncio.sleep(0.1)
        await asyncio.gather(*(ud(x) for x in names))
        (out / "us/daily.json").write_text(json.dumps(udaily))
        from zoneinfo import ZoneInfo
        et = ZoneInfo("America/New_York")
        byday = {}
        for sym, rws in udaily.items():
            for t_, o, h, l, c, v in rws:
                dd = datetime.fromtimestamp(t_, et).strftime("%Y%m%d")
                if dd >= since:
                    byday.setdefault(dd, []).append((c * v, sym))
        uuni = {dd: [x for _, x in sorted(v, reverse=True)[:limit or top]] for dd, v in byday.items()}
        (out / "us/universe.json").write_text(json.dumps(uuni))
        need = sorted(set(sum(uuni.values(), [])))
        print("미국", len(uuni), "일 ·", len(need), "종목", flush=True)
        await asyncio.gather(*[y1m(s, x, out / f"us/min/{x}.json") for x in need + ["SPY", "QQQ"]])
    for m in ("kr", "us"):
        p = out / f"{m}_ds.pkl"
        if p.exists():
            p.unlink()
    print("받기 끝", stats, flush=True)


def build(out: Path, market: str):
    from backtest.market_replay import ReplayDataset
    from core.market import MARKETS
    cache = out / f"{market.lower()}_ds.pkl"
    if cache.exists():
        return pickle.loads(cache.read_bytes())
    tz, m = MARKETS[market].tz, market.lower()

    def bars_of(path):
        return [{"t": datetime.fromtimestamp(t, tz).replace(second=0, microsecond=0), "o": o, "h": h, "l": l, "c": c, "v": float(v)}
                for t, o, h, l, c, v in json.loads(path.read_text())]

    def closes(rows):
        ds_ = [(datetime.fromtimestamp(r[0], tz).date(), r[4]) for r in rows]
        return [(d1, c0) for (d0, c0), (d1, _) in zip(ds_, ds_[1:])]
    uni = json.loads((out / f"{m}/universe.json").read_text())
    syms = sorted(set(sum(uni.values(), [])))
    bars, pc, names, ib, ipc = {}, {}, {}, {}, {}
    if market == "KR":
        daily = json.loads((out / "kr/daily.json").read_text())
        stocks = json.loads((out / "kr/stocks.json").read_text())
        extra = json.loads((out / "kr/extra_daily.json").read_text())
        for s in syms:
            p = out / f"kr/min/{s}.json"
            if not p.exists():
                continue
            bars[s] = bars_of(p)
            names[s] = stocks.get(s, {}).get("name", s)
            rows = sorted(daily.get(s, []), key=lambda r: r["localDate"])
            for a, b in zip(rows, rows[1:]):
                pc[(s, datetime.strptime(b["localDate"], "%Y%m%d").date())] = a["closePrice"]
        for ix in ("KOSPI", "KOSDAQ"):
            ib[ix] = bars_of(out / f"kr/min/{ix}.json")
            for d1, c0 in closes(extra[ix]):
                ipc[(ix, d1)] = c0
        for c, (_, nm) in INVERSE["KR"].items():
            p = out / f"kr/min/{c}.json"
            if p.exists():
                bars[c], names[c] = bars_of(p), nm
                for d1, c0 in closes(extra.get(c, [])):
                    pc[(c, d1)] = c0
    else:
        daily = json.loads((out / "us/daily.json").read_text())
        nm = json.loads((out / "us/names.json").read_text())
        for s in syms + ["SPY", "QQQ"]:
            p = out / f"us/min/{s}.json"
            if not p.exists():
                continue
            bars[s] = bars_of(p)
            names[s] = nm.get(s, s)
            if s in daily:
                cl = closes(daily[s])
            else:                                    # SPY·QQQ: 분봉 마지막 값으로 일별 종가
                last = {}
                for b in bars[s]:
                    last[b["t"].date()] = b["c"]
                dl = sorted(last.items())
                cl = [(d1, c0) for (d0, c0), (d1, _) in zip(dl, dl[1:])]
            for d1, c0 in cl:
                pc[(s, d1)] = c0
    u = {datetime.strptime(d, "%Y%m%d").date(): [s for s in v if s in bars] for d, v in uni.items()}
    ds = ReplayDataset(bars, pc, names, u, ib, ipc)
    cache.write_bytes(pickle.dumps(ds))
    return ds


def factory(market: str, ov: dict):
    from config.settings import Settings

    def f():
        s = Settings()
        s.market = market
        s.apply_market_defaults()
        s.mode = "paper"
        s.risk.catastrophe_stop = False
        s.notify.telegram_enabled = False
        if market == "KR":      # 야후 국내 1분봉은 14:59 까지만 있어 마감 일정을 30분 당긴다
            s.schedule.entry_cutoff, s.schedule.liquidation_start, s.schedule.liquidation_deadline = "14:40", "14:45", "14:55"
        if "strategy.name" in ov:
            s.strategy.name = ov["strategy.name"]
            s.apply_strategy_preset()
        for k, v in ov.items():
            sec, a = k.split(".")
            setattr(getattr(s, sec), a, v)
        return s
    return f


async def run(out: Path, market: str, cfg_path: str, out_path: str, max_days: int | None) -> None:
    import logging
    logging.disable(logging.WARNING)
    from backtest.market_replay import run_replay
    ds = build(out, market)
    days = [d for d in ds.days() if d < datetime.now(timezone.utc).date()]         # 오늘(진행 중인 날)은 빼고
    if max_days:
        days = days[-max_days:]
    results = []
    for name, ov in json.loads(Path(cfg_path).read_text(encoding="utf-8")).items():
        t0 = time.time()
        r = await run_replay(factory(market, ov), ds, days, progress=lambda *_: None)
        per = [(str(d["day"]), d["net_pct"], d["trades"]) for d in r["per_day"]]
        h = len(per) // 2
        row = {"name": name, "ov": ov, "net_pct": r["net_pct"], "first_half": sum(x for _, x, _ in per[:h]), "second_half": sum(x for _, x, _ in per[h:]),
               "trades": r["trades"], "win": r["win_rate"], "mdd": r["mdd_pct"], "pos_days": sum(1 for _, x, _ in per if x > 0), "days": len(per),
               "by_reason": r["by_reason"], "per_day": per}
        results.append(row)
        print(f"{name:<26} 전체 {row['net_pct'] * 100:+6.2f}% · 앞 {row['first_half'] * 100:+6.2f}% · 뒤 {row['second_half'] * 100:+6.2f}% · "
              f"{row['trades']}건 · 승률 {row['win'] * 100:.0f}% · 이익 난 날 {row['pos_days']}/{len(per)} ({time.time() - t0:.0f}초)", flush=True)
        Path(out_path).write_text(json.dumps(results, ensure_ascii=False, indent=1, default=str), encoding="utf-8")


def main() -> None:
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    f = sub.add_parser("fetch")
    f.add_argument("--out", required=True)
    f.add_argument("--top", type=int, default=150)
    f.add_argument("--limit", type=int)
    r = sub.add_parser("run")
    r.add_argument("market", choices=["KR", "US"])
    r.add_argument("configs")
    r.add_argument("result")
    r.add_argument("--out", required=True)
    r.add_argument("--days", type=int)
    a = ap.parse_args()
    if a.cmd == "fetch":
        asyncio.run(fetch(Path(a.out), a.top, a.limit))
    else:
        asyncio.run(run(Path(a.out), a.market, a.configs, a.result, a.days))


if __name__ == "__main__":
    main()
