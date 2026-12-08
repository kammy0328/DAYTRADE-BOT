"""야후 일봉 (최대 기간) → cache/*.json"""
import json, os, subprocess, sys
OUT = os.path.join(os.path.dirname(__file__), "cache")
os.makedirs(OUT, exist_ok=True)
SYMS = ["^KS11", "^GSPC", "KRW=X", "GC=F", "069500.KS", "360750.KS", "411060.KS", "^VIX"]
for s in SYMS:
    p = os.path.join(OUT, s.replace("^", "").replace("=", "_") + ".json")
    if os.path.exists(p):
        continue
    out = subprocess.run(["curl", "-s", "-m", "40", "-A", "Mozilla/5.0", f"https://query1.finance.yahoo.com/v8/finance/chart/{s}?interval=1d&period1=0&period2=9999999999"],
                         capture_output=True, text=True).stdout
    r = json.loads(out)["chart"]["result"][0]
    q = r["indicators"]["quote"][0]
    rows = [[t, c] for t, c in zip(r["timestamp"], q["close"]) if c]
    json.dump(rows, open(p, "w"))
    print(s, len(rows))
