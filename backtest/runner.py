"""백테스트 러너 — 라이브와 같은 전략·리스크·주문·가상체결 코드를 과거 1분봉에 재생한다.

데이터
  data/bars/<종목코드>.csv   (열: ts,o,h,l,c,v  · ts 는 ISO8601, KST)
  --fetch 를 주면 토스 API(.env 필요)로 최근 N일 1분봉을 받아 위 경로에 저장한다.
  --synthetic 은 동작 확인용 가상 데이터(무작위)로 돌린다. 성과 판단용이 아니다.

예시
  python -m backtest.runner --symbols 005930,000660 --fetch --days 20
  python -m backtest.runner --symbols 005930 --grid risk.stop_loss_pct=0.01,0.012,0.015 risk.trail_pct=0.006,0.008
  python -m backtest.runner --synthetic 5

체결 모델: 1분봉 OHLC 를 시가→(양봉이면 저가→고가, 음봉이면 고가→저가)→종가 순서의 틱 4개로 쪼개 재생.
같은 봉 안에서 손절과 익절이 모두 닿는 경우 보수적으로 불리한 쪽이 먼저 일어난 것으로 간주된다(음봉 고가→저가).
"""
from __future__ import annotations

import argparse
import asyncio
import csv
import itertools
import math
import random
import sys
from collections import defaultdict
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from broker.paper_broker import PaperBroker  # noqa: E402
from config.settings import DATA_DIR, Settings, load_settings  # noqa: E402
from core.clock import KST, MarketSchedule, Phase, SimClock  # noqa: E402
from core.models import ExitReason, Tick  # noqa: E402
from core.ticks import round_to_tick  # noqa: E402
from execution.order_manager import OrderManager  # noqa: E402
from execution.portfolio import Portfolio  # noqa: E402
from execution.risk_manager import RiskManager  # noqa: E402
from market_data.candle_builder import CandleBuilder  # noqa: E402
from storage.logger_db import build_report, format_report  # noqa: E402
from strategy.momentum_breakout import make_strategy  # noqa: E402

BARS_DIR = DATA_DIR / "bars"


def load_bars(symbol: str) -> list[dict]:
    p = BARS_DIR / f"{symbol}.csv"
    out = []
    with p.open(encoding="utf-8") as f:
        for r in csv.DictReader(f):
            out.append({"t": datetime.fromisoformat(r["ts"]), "o": float(r["o"]), "h": float(r["h"]),
                        "l": float(r["l"]), "c": float(r["c"]), "v": float(r["v"])})
    out.sort(key=lambda b: b["t"])
    return out


def save_bars(symbol: str, bars: list[dict]) -> None:
    BARS_DIR.mkdir(parents=True, exist_ok=True)
    with (BARS_DIR / f"{symbol}.csv").open("w", encoding="utf-8", newline="") as f:
        w = csv.writer(f)
        w.writerow(["ts", "o", "h", "l", "c", "v"])
        for b in bars:
            w.writerow([b["t"].isoformat(), b["o"], b["h"], b["l"], b["c"], b["v"]])


async def fetch_bars(settings: Settings, symbols: list[str], days: int) -> None:
    from broker.toss_client import TossClient
    cli = TossClient(settings, trading_enabled=False)
    await cli.start()
    try:
        for sym in symbols:
            bars: list[dict] = []
            before = None
            target = days * 381
            while len(bars) < target:
                chunk = await cli.get_candles_1m(sym, 200, before=before)
                if not chunk:
                    break
                bars = chunk + bars
                before = chunk[0]["t"] - timedelta(minutes=1)
            save_bars(sym, bars)
            print(f"{sym}: {len(bars)}개 분봉 저장")
    finally:
        await cli.close()


def synthetic_bars(symbol: str, days: int, seed: int) -> list[dict]:
    rng = random.Random(seed)
    out = []
    price = rng.choice([8_000, 23_000, 61_000])
    d = datetime(2026, 11, 2, tzinfo=KST)
    made = 0
    while made < days:
        if d.weekday() < 5:
            made += 1
            t = d.replace(hour=9, minute=0)
            burst = 0
            for i in range(381):
                if burst <= 0 and rng.random() < 0.02:
                    burst = rng.randint(3, 10)
                drift = 0.0012 if burst > 0 else 0.0
                burst -= 1
                o = price
                c = max(100, o * (1 + rng.gauss(drift, 0.0025)))
                h = max(o, c) * (1 + abs(rng.gauss(0, 0.0012)))
                l = min(o, c) * (1 - abs(rng.gauss(0, 0.0012)))
                v = 20_000 * (0.6 + 2 * math.exp(-i / 40) + 0.8 * math.exp(-(380 - i) / 30)) * (3 if burst > 0 else 1)
                v *= rng.uniform(0.6, 1.4)
                out.append({"t": t + timedelta(minutes=i), "o": round_to_tick(o), "h": round_to_tick(h, "up"),
                            "l": round_to_tick(l, "down"), "c": round_to_tick(c), "v": v})
                price = c
        d += timedelta(days=1)
    return out


class Backtester:
    def __init__(self, settings: Settings, data: dict[str, list[dict]]):
        self.s = settings
        self.data = data
        self.s.risk.catastrophe_stop = False

    async def run(self) -> dict:
        by_day: dict = defaultdict(lambda: defaultdict(list))
        for sym, bars in self.data.items():
            for b in bars:
                by_day[b["t"].date()][sym].append(b)
        days = sorted(by_day)
        all_trades: list[dict] = []
        daily = []
        for i, day in enumerate(days):
            prev_days = days[max(0, i - self.s.scanner.rvol_lookback_days):i]
            trades = await self._run_day(day, by_day[day], [by_day[d] for d in prev_days])
            daily.append(build_report(trades, self.s.risk.capital, day.isoformat()))
            all_trades.extend(trades)
        total = build_report(all_trades, self.s.risk.capital, f"{days[0]}~{days[-1]}" if days else "")
        total["days"] = len(days)
        total["daily"] = daily
        total["trade_rows"] = all_trades
        return total

    async def _run_day(self, day, bars_by_sym: dict, history: list[dict]) -> list[dict]:
        s = self.s
        start = datetime.combine(day, datetime.min.time(), tzinfo=KST).replace(hour=8, minute=59)
        clock = SimClock(start, manual=True)
        sched = MarketSchedule(s)
        paper = PaperBroker(s, clock, cash=s.risk.capital, participation=0.3)
        pf = Portfolio(s)
        risk = RiskManager(s, pf, clock)
        cb = CandleBuilder(grace_s=0)
        strat = make_strategy(s)
        last: dict[str, float] = {}
        om = OrderManager(s, paper, pf, risk, clock, last_price=last.get)
        paper.on_order_update = om.on_broker_update
        for sym in bars_by_sym:
            hist = [h[sym] for h in history if sym in h]
            if hist:
                cb.set_history_profile(sym, hist)
            cb.get(sym).seeded = True
        pending: list = []

        def on_close(sym, bar):
            ph = sched.phase(clock.now())
            if ph != Phase.TRADING or risk.kill.active:
                return
            sig = strat.on_bar_close(sym, bar, cb.series[sym], clock.now())
            if sig is None:
                return
            ser = cb.series[sym]
            rv = ser.rvol(clock.now())
            if rv is not None and rv < s.scanner.min_rvol:
                return
            if risk.entry_block(sym, ph, om.active_order(sym) is not None):
                return
            stop = risk.initial_stop(sig, sig.price)
            qty = risk.size(sig.price, stop, paper.cash)
            if qty >= 1:
                pending.append(om.submit_entry(sig, qty, stop))

        cb.on_close.append(on_close)
        # 틱 시퀀스 생성
        ticks: list[Tick] = []
        for sym, bars in bars_by_sym.items():
            for b in bars:
                path = [b["o"], b["l"], b["h"], b["c"]] if b["c"] >= b["o"] else [b["o"], b["h"], b["l"], b["c"]]
                for k, p in enumerate(path):
                    ticks.append(Tick(sym, p, b["v"] / 4, b["t"] + timedelta(seconds=1 + k * 14)))
        ticks.sort(key=lambda t: t.ts)
        liq_done = False
        for t in ticks:
            clock.set(t.ts)
            cb.on_timer(t.ts)
            last[t.symbol] = t.price
            paper.on_market_tick(t)
            cb.on_tick(t)
            await _drain()
            for co in pending:
                await co
            pending.clear()
            await _drain()
            ph = sched.phase(t.ts)
            p = pf.positions.get(t.symbol)
            if p is not None:
                sig = risk.evaluate(p, t.price, t.ts)
                if sig is not None:
                    p.exiting = True
                    await om.submit_exit(sig.symbol, sig.qty, sig.reason)
            if ph in (Phase.LIQUIDATION, Phase.CLOSING_AUCTION) and not liq_done:
                liq_done = True
                await om.cancel_all()
                for sym, pp in list(pf.positions.items()):
                    await om.submit_exit(sym, pp.qty, ExitReason.MARKET_CLOSE)
            if risk.check_kill_switch():
                await om.cancel_all()
                for sym, pp in list(pf.positions.items()):
                    await om.submit_exit(sym, pp.qty, ExitReason.KILL_SWITCH)
            await om.manage()
            await _drain()
        # 남은 포지션은 마지막 가격으로 정리
        for sym, pp in list(pf.positions.items()):
            await om.submit_exit(sym, pp.qty, ExitReason.MARKET_CLOSE)
            paper.on_market_tick(Tick(sym, last.get(sym, pp.avg_price), 1e9, clock.now()))
            await _drain()
        return [{"day": day.isoformat(), "symbol": tr.symbol, "entry_time": tr.entry_time.isoformat(),
                 "exit_time": tr.exit_time.isoformat(), "qty": tr.qty, "entry_price": tr.entry_price,
                 "exit_price": tr.exit_price, "gross": tr.gross_pnl, "costs": tr.costs, "net": tr.net_pnl,
                 "reason": tr.reason.value} for tr in pf.trades]


async def _drain(n: int = 4) -> None:
    for _ in range(n):
        await asyncio.sleep(0)


def parse_grid(items: list[str]) -> list[dict]:
    keys, values = [], []
    for it in items:
        k, v = it.split("=")
        keys.append(k)
        values.append([float(x) if x.replace(".", "", 1).isdigit() else x for x in v.split(",")])
    return [dict(zip(keys, combo)) for combo in itertools.product(*values)] or [{}]


def apply(settings: Settings, params: dict) -> None:
    for k, v in params.items():
        sec, attr = k.split(".")
        obj = getattr(settings, sec)
        cur = getattr(obj, attr)
        setattr(obj, attr, type(cur)(v))


async def main_async(args) -> None:
    base = load_settings("paper")
    if args.fetch:
        await fetch_bars(base, args.symbols.split(","), args.days)
    data: dict[str, list[dict]] = {}
    if args.synthetic:
        for i in range(3):
            data[f"SYN{i}"] = synthetic_bars(f"SYN{i}", args.synthetic, seed=i + 1)
    else:
        for sym in args.symbols.split(","):
            data[sym] = load_bars(sym)
    results = []
    for params in parse_grid(args.grid or []):
        s = load_settings("paper")
        apply(s, params)
        res = await Backtester(s, data).run()
        results.append((params, res))
        label = " ".join(f"{k.split('.')[-1]}={v}" for k, v in params.items()) or "기본 설정"
        print(f"\n== {label} ==")
        print(format_report(res))
        print(f"거래일 {res['days']}일 · 손익팩터 {res['profit_factor'] if res['profit_factor'] is not None else '-'}")
    if len(results) > 1:
        print("\n순손익 순위")
        for params, r in sorted(results, key=lambda x: x[1]["net"], reverse=True):
            print(f"  {r['net']:+12,.0f}원  승률 {r['win_rate']*100:4.0f}%  MDD {r['mdd_pct']*100:5.2f}%  {params}")
    out = DATA_DIR / "backtest_trades.csv"
    best = max(results, key=lambda x: x[1]["net"])[1]
    if best["trade_rows"]:
        out.parent.mkdir(parents=True, exist_ok=True)
        with out.open("w", encoding="utf-8-sig", newline="") as f:
            w = csv.DictWriter(f, fieldnames=list(best["trade_rows"][0].keys()))
            w.writeheader()
            w.writerows(best["trade_rows"])
        print(f"\n거래 내역: {out}")


def main() -> None:
    ap = argparse.ArgumentParser(description="1분봉 백테스트")
    ap.add_argument("--symbols", default="")
    ap.add_argument("--fetch", action="store_true", help="토스 API 로 분봉 내려받기")
    ap.add_argument("--days", type=int, default=20)
    ap.add_argument("--synthetic", type=int, default=0, help="가상 데이터 N일로 동작 확인")
    ap.add_argument("--grid", nargs="*", help="예: risk.stop_loss_pct=0.01,0.012 risk.trail_pct=0.006,0.008")
    asyncio.run(main_async(ap.parse_args()))


if __name__ == "__main__":
    main()
