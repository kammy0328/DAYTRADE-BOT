"""시장 필터 완화안 · 하락장 인버스 ETF 리플레이. 사용: python grid_inv.py KR|US config.json out.json"""
import asyncio, json, sys, time
from datetime import date, datetime
sys.path.insert(0, "/home/claude/daytrade_bot"); sys.path.insert(0, "/home/claude/scratch")
import logging; logging.disable(logging.WARNING)
from core.market import MARKETS
from backtest.market_replay import run_replay
from ds2 import build, _bars
from grid import factory
D = "/home/claude/data2"
INV = {"US": {"SQQQ": "ProShares UltraPro Short QQQ", "SH": "ProShares Short S&P500", "PSQ": "ProShares Short QQQ",
              "SPXU": "ProShares UltraPro Short S&P500", "QID": "ProShares UltraShort QQQ", "SDS": "ProShares UltraShort S&P500"},
       "KR": {"114800": "KODEX 인버스", "252670": "KODEX 200선물인버스2X", "251340": "KODEX 코스닥150선물인버스"}}

def add_inverse(ds, market):
    tz = MARKETS[market].tz
    daily = json.load(open(f"{D}/inv_daily.json"))
    for sym, nm in INV[market].items():
        ds.bars[sym] = _bars(f"{D}/{market.lower()}/min/{sym}.json", tz)
        ds.names[sym] = nm
        rows = [(datetime.fromtimestamp(r[0], tz).date(), r[4]) for r in daily[sym]]
        for (d0, c0), (d1, _) in zip(rows, rows[1:]):
            ds.prev_close[(sym, d1)] = c0
    return ds

async def main():
    market, cfg_path, out_path = sys.argv[1:4]
    ds = add_inverse(build(market), market)
    days = [d for d in ds.days() if d <= date(2026, 12, 4 if market == "US" else 5)]
    cfgs = json.load(open(cfg_path))
    results = []
    for name, ov in cfgs.items():
        t0 = time.time()
        r = await run_replay(factory(market, ov), ds, days, progress=lambda *_: None)
        rows = r.pop("trade_rows", None) or []
        per = [(d["day"], round(d["net_pct"] * 100, 2), d["trades"]) for d in r["per_day"]]
        r.pop("per_day", None)
        inv = [t for t in rows if (t.get("symbol") if isinstance(t, dict) else None) in INV[market]]
        results.append({"name": name, "ov": ov, "net_pct": r["net_pct"], "trades": r["trades"], "win": r["win_rate"],
                        "pf": r["profit_factor"], "mdd": r["mdd_pct"], "per_day": per, "inv_trades": inv,
                        "pos_days": sum(1 for _, x, _ in per if x > 0), "days": len(per), "by_reason": r["by_reason"]})
        print(f"{name:<22} net {r['net_pct']*100:+6.2f}%  trades {r['trades']:3d}  win {r['win_rate']*100:3.0f}%  "
              f"pf {r['profit_factor'] if r['profit_factor'] is None else round(r['profit_factor'],2)}  mdd {r['mdd_pct']*100:.2f}%  "
              f"+days {results[-1]['pos_days']}/{len(per)}  inv {len(inv)}  ({time.time()-t0:.0f}s)", flush=True)
        json.dump(results, open(out_path, "w"), ensure_ascii=False, default=str)

if __name__ == "__main__":
    asyncio.run(main())
