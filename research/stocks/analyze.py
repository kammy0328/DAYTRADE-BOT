import json, sys
m = sys.argv[1]
R = json.load(open(f"all_{m}_out.json"))
base = R[0]; days = [d for d, _, _ in base["per_day"]]; h = len(days) // 2
bd = {d: p for d, p, _ in base["per_day"]}
print(f"{'설정':<18}{'순익':>7}{'앞':>7}{'뒤':>7}{'거래':>5}{'승률':>5}{'MDD':>6} {'+일':>4} {'현재보다 나은 날/못한 날':>14}  인버스 제외")
for r in R:
    pd_ = {d: p for d, p, _ in r["per_day"]}
    a = sum(pd_[d] for d in days[:h]); b = sum(pd_[d] for d in days[h:])
    better = sum(1 for d in days if pd_[d] > bd[d] + 0.005); worse = sum(1 for d in days if pd_[d] < bd[d] - 0.005)
    inv = sum(t["net"] for t in r["inv_trades"])
    cap = 10_000_000 if m == "kr" else None
    ex = f"{r['net_pct']*100 - inv/cap*100:+.2f}" if cap and r["inv_trades"] else ""
    print(f"{r['name']:<18}{r['net_pct']*100:>+7.2f}{a:>+7.2f}{b:>+7.2f}{r['trades']:>5}{r['win']*100:>5.0f}{r['mdd']*100:>6.2f} {r['pos_days']:>4} {better:>8}/{worse:<5}  {ex}")
