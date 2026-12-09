"""야후 일봉 (수정 종가 포함) 받아 cache/ 에 저장."""
import json, subprocess, sys, pathlib, time
C = pathlib.Path(__file__).parent / "cache"
def get(sym):
    p = C / f"{sym.replace('^', '_').replace('=', '_')}.json"
    if p.exists() and time.time() - p.stat().st_mtime < 86400:
        return json.loads(p.read_text())
    out = subprocess.run(["curl", "-s", "-m", "40", "-A", "Mozilla/5.0",
                          f"https://query1.finance.yahoo.com/v8/finance/chart/{sym}?interval=1d&period1=0&period2=9999999999&events=div"],
                         capture_output=True, text=True).stdout
    r = json.loads(out)["chart"]["result"][0]
    q = r["indicators"]["quote"][0]; adj = r["indicators"].get("adjclose", [{}])[0].get("adjclose")
    d = {"t": r["timestamp"], "o": q["open"], "h": q["high"], "l": q["low"], "c": q["close"], "v": q["volume"], "a": adj,
         "off": r["meta"].get("gmtoffset", 0)}
    p.write_text(json.dumps(d)); return d
if __name__ == "__main__":
    for s in sys.argv[1:]:
        try:
            d = get(s); print(s, len(d["t"]), time.strftime("%Y-%m-%d", time.gmtime(d["t"][0])))
        except Exception as e:
            print(s, "실패", e)
