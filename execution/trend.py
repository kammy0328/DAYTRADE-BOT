"""중기 추세 투자 (국내 · 미국): 주식 ETF 세 개를 1/3씩, 월말 종가가 150일 평균 위인 것만 들고, 아래인 것의 몫은
현금성 ETF 로 둔다. 한 달에 한 번 (월초 첫 거래일, 개장 30분 뒤) 맞춘다.

근거 (research/midterm, 야후 일봉 · 비용 포함 · 신호 다음 날 거래)
- 국내 (원화, 2005~2026, KOSPI200 · S&P500 · 나스닥100): 연 +11.2% · 최대 하락 -23% (그냥 1/3씩 보유: 연 +13.7% · -33%)
- 미국 (달러, 2003~2026, SPY · QQQ · EFA): 연 +9.7% · 최대 하락 -23% (그냥 보유: 연 +11.7% · -56%)
- 수익은 그냥 들고 있는 것보다 연 2%p 정도 낮지만, 2008년(-12~-15% vs -24~-40%)·2022년(-13~-18% vs -21~-22%) 같은 해에
  덜 잃는다. 150일 대신 100·200·250일로 바꿔도 결과가 비슷했다 (한 값에 맞춘 결과가 아님).
- 과거 3년 성적이 좋은 설정으로 자주 갈아타는 방식은 오히려 나빴다 (연 6.9% vs 고정 9.4%) → 규칙은 고정.

운영 (동전주 탭처럼 가상 → 실거래)
- 처음엔 가상 매매. 올리는 조건 (모두): 앱이 매주 다시 하는 긴 기간 검증 통과 · 메인 단타가 실거래 · 가상으로 5거래일 ·
  쓸 돈이 최소 금액 이상 (국내 50만원 · 미국 $600) · 내려온 지 10일 지남.
- 내리는 조건: 메인 단타가 실거래가 아님 · 검증 두 번 연속 실패 · 쓸 돈이 최소의 절반 아래. 내릴 때 실제 보유 ETF 는
  팔지 않고 그대로 둔다 (다시 올라오면 이어서 관리).
- 실거래로 산 ETF 는 단타 봇이 팔지 않는 보유분(baseline)에 넣는다. 이 기능은 자기가 산 수량까지만 판다.
"""
from __future__ import annotations

import asyncio
import json
import logging
import math
import time
from datetime import date, datetime, timedelta
from pathlib import Path

from core.live_lock import REASON as LOCK_REASON, live_lock
from core.tasks import spawn

log = logging.getLogger("trend")

MA_DAYS = 150
DEFAULT_SHARE = 0.10                 # 총자산 중 이 기능 몫 (시장마다)
MIN_LIVE = {"KR": 500_000.0, "US": 600.0}
PAPER_CAP = {"KR": 1_000_000.0, "US": 1_000.0}     # 총자산을 모를 때 가상 금액
PAPER_DAYS = 5
COOLDOWN_DAYS = 10
FEE = {"KR": 0.00015, "US": 0.001}
REBAL_BAND = 0.03                    # 목표와 몫의 3% 안쪽 차이는 사고팔지 않음 (잔 매매 줄이기)
WINDOW = {"KR": ((9, 30), (15, 0)), "US": ((10, 0), (15, 30))}   # 현지 시각, 이 사이에만 주문
VALID_EVERY_S = 7 * 86400
DATA_EVERY_S = 6 * 3600

UNIV = {
    "KR": {"risk": [("102110", "TIGER 200", "102110.KS"), ("379800", "KODEX 미국S&P500", "379800.KS"),
                    ("379810", "KODEX 미국나스닥100", "379810.KS")],
           "cash": ("357870", "TIGER CD금리투자KIS(합성)", "357870.KS")},
    "US": {"risk": [("SPYM", "S&P500 (SPYM)", "SPYM"), ("QQQM", "나스닥100 (QQQM)", "QQQM"), ("IEFA", "미국 외 선진국 (IEFA)", "IEFA")],
           "cash": ("SHY", "미국 단기국채 1~3년 (SHY)", "SHY")},
}
# 긴 기간 검증용 (같은 지수를 오래 추적한 것). 국내는 원화로 환산, 현금은 연 3%
PROXY = {
    "KR": {"risk": [("^KS11", "102110.KS", False), ("SPY", None, True), ("QQQ", None, True)], "cash_rate": 0.03},
    "US": {"risk": [("SPY", None, False), ("QQQ", None, False), ("EFA", None, False)], "cash": "SHY"},
}
YAHOO = "https://query1.finance.yahoo.com/v8/finance/chart/{s}?interval=1d&range={r}"
# 12-10: range=max 는 월봉으로 내려온다 (SPY 408줄) → 긴 기간은 기간을 숫자로 줘야 일봉
YAHOO_ALL = "https://query1.finance.yahoo.com/v8/finance/chart/{s}?interval=1d&period1=0&period2={t}"


# ------------------------------------------------------------------ 계산 (순수 함수)
def month_key(d: date) -> str:
    return f"{d.year:04d}-{d.month:02d}"


def signal(bars: list[tuple[date, float]], asof: date, n: int = MA_DAYS) -> dict | None:
    """이번 달 신호: 지난달 마지막 거래일 종가가 그날까지 n일 평균 위인가. bars 는 날짜순 (날짜, 종가)."""
    first = asof.replace(day=1)
    idx = -1
    for i, (d, _c) in enumerate(bars):
        if d < first:
            idx = i
        else:
            break
    if idx < n - 1:
        return None
    win = [c for _d, c in bars[idx - n + 1: idx + 1]]
    ma = sum(win) / n
    d, c = bars[idx]
    return {"day": d.isoformat(), "close": c, "ma": ma, "above": c > ma, "gap": c / ma - 1}


def targets(market: str, bars: dict[str, list[tuple[date, float]]], asof: date) -> tuple[dict[str, float], dict]:
    """종목별 목표 비중과 신호. 신호를 못 구한 종목의 몫은 현금성 ETF 로."""
    u = UNIV[market]
    n = len(u["risk"])
    w = {s: 0.0 for s, _n, _y in u["risk"]}
    cash = u["cash"][0]
    w[cash] = 0.0
    sig = {}
    for s, _nm, _y in u["risk"]:
        g = signal(bars.get(s) or [], asof)
        sig[s] = g
        if g and g["above"]:
            w[s] += 1 / n
        else:
            w[cash] += 1 / n
    return w, sig


def plan_orders(w: dict[str, float], budget: float, holds: dict[str, int], px: dict[str, float],
                band: float = REBAL_BAND) -> list[tuple[str, str, int]]:
    """목표 비중 × 몫 → 정수 주. 파는 것 먼저. 목표와 지금 평가액 차이가 몫의 band 안이면 그대로 둔다."""
    sells, buys = [], []
    for s in sorted(set(w) | set(holds)):
        p = px.get(s)
        have = int(holds.get(s, 0))
        if not p or p <= 0:
            continue
        tgt_v = budget * w.get(s, 0.0)
        if abs(tgt_v - have * p) < budget * band and not (w.get(s, 0.0) == 0 and have > 0):
            continue
        want = int(math.floor(tgt_v / (p * 1.003))) if tgt_v > 0 else 0
        if want < have:
            sells.append((s, "SELL", have - want))
        elif want > have:
            buys.append((s, "BUY", want - have))
    return sells + buys


def _stats(rets: list[float]) -> dict:
    if len(rets) < 60:
        return {}
    eq, pk, mdd = 1.0, 1.0, 0.0
    for r in rets:
        eq *= 1 + r
        pk = max(pk, eq)
        mdd = min(mdd, eq / pk - 1)
    yrs = len(rets) / 252
    cagr = eq ** (1 / yrs) - 1 if eq > 0 else -1.0
    mu = sum(rets) / len(rets)
    sd = math.sqrt(sum((r - mu) ** 2 for r in rets) / max(1, len(rets) - 1)) * math.sqrt(252)
    return {"cagr": cagr, "mdd": mdd, "vol": sd, "sharpe": cagr / sd if sd else 0.0, "years": round(yrs, 1)}


def simulate(series: dict[str, list[tuple[date, float]]], risk: list[str], cash: str | None, cash_rate: float,
             cost: float, start: date | None = None, n: int = MA_DAYS) -> dict:
    """규칙과 '그냥 1/N 보유(월말 맞춤)'의 일별 수익 (모든 종목이 있는 날만).
    규칙: 월말 종가로 신호 → 다음 거래일 종가에 맞춤 (하루 늦게, 보수적). 맞춘 날 거래 비용을 뺀다."""
    names = risk + ([cash] if cash else [])
    keys = sorted(set.intersection(*[{d for d, _c in series[s]} for s in names]))
    px = {s: dict(series[s]) for s in names}
    hist: dict[str, list[float]] = {s: [] for s in risk}
    wr = {s: 0.0 for s in risk}
    wr_c = 1.0                                       # 처음엔 현금 (첫 월말 신호부터)
    wh = {s: 1 / len(risk) for s in risk}
    pending = None
    rule, hold, days = [], [], []
    for i, d in enumerate(keys):
        for s in risk:
            hist[s].append(px[s][d])
        if i == 0:
            continue
        p0 = keys[i - 1]
        rs = {s: px[s][d] / px[s][p0] - 1 for s in risk}
        rc = (px[cash][d] / px[cash][p0] - 1) if cash else cash_rate / 252
        r_rule = sum(wr[s] * rs[s] for s in risk) + wr_c * rc
        r_hold = sum(wh[s] * rs[s] for s in risk)
        tot = 1 + r_rule
        wr = {s: wr[s] * (1 + rs[s]) / tot for s in risk}
        wr_c = wr_c * (1 + rc) / tot
        th = 1 + r_hold
        wh = {s: wh[s] * (1 + rs[s]) / th for s in risk}
        if pending is not None:                      # 어제(월말) 정한 목표로 오늘 종가에 맞춤
            tw = pending
            tc = 1.0 - sum(tw.values())
            r_rule -= (sum(abs(tw[s] - wr[s]) for s in risk) + abs(tc - wr_c)) * cost
            wr, wr_c, pending = dict(tw), tc, None
        nxt = keys[i + 1] if i + 1 < len(keys) else None
        if nxt is not None and nxt.month != d.month:   # 월말
            pending = {s: ((1 / len(risk)) if len(hist[s]) >= n and hist[s][-1] > sum(hist[s][-n:]) / n else 0.0)
                       for s in risk}
            eq = {s: 1 / len(risk) for s in risk}      # 보유: 월말 종가에 1/N 로
            r_hold -= sum(abs(eq[s] - wh[s]) for s in risk) * cost
            wh = eq
        if start is None or d >= start:
            rule.append(r_rule)
            hold.append(r_hold)
            days.append(d)
    return {"days": days, "rule": rule, "hold": hold}


def validate(market: str, series: dict[str, list[tuple[date, float]]]) -> dict:
    """긴 기간 · 최근 5년 규칙 vs 그냥 보유. 통과: 긴 기간 최대 하락이 보유보다 5%p 이상 작고, 연 수익 4% 이상, 최근 5년도 이익."""
    p = PROXY[market]
    risk = [x[0] for x in p["risk"]]
    cash = p.get("cash")
    sim = simulate(series, risk, cash, p.get("cash_rate", 0.03), 0.0007 if market == "KR" else 0.0015)
    if len(sim["rule"]) < 252 * 5:
        return {"ok": False, "why": "검증할 일봉이 부족합니다", "at": 0.0, "short": True}   # at=0: 30분 뒤 다시
    rule, hold = _stats(sim["rule"]), _stats(sim["hold"])
    n5 = 252 * 5
    rule5, hold5 = _stats(sim["rule"][-n5:]), _stats(sim["hold"][-n5:])
    ok = rule["mdd"] > hold["mdd"] + 0.05 and rule["cagr"] > 0.04 and rule5["cagr"] > 0
    first = sim["days"][0].isoformat()
    why = (f"{first[:4]}년부터 연 {rule['cagr'] * 100:+.1f}% · 최대 하락 {rule['mdd'] * 100:.0f}% "
           f"(그냥 보유 연 {hold['cagr'] * 100:+.1f}% · {hold['mdd'] * 100:.0f}%), 최근 5년 연 {rule5['cagr'] * 100:+.1f}% "
           f"(보유 {hold5['cagr'] * 100:+.1f}%)")
    return {"ok": ok, "why": why if ok else "검증 실패: " + why, "rule": rule, "hold": hold, "rule5": rule5, "hold5": hold5,
            "from": first, "at": time.time()}


def _weekdays_between(a: str, b: str) -> int:
    d0, d1 = date.fromisoformat(a), date.fromisoformat(b)
    n, d = 0, d0
    while d < d1:
        d += timedelta(days=1)
        if d.weekday() < 5:
            n += 1
    return n


# ------------------------------------------------------------------ 운영
class TrendSleeves:
    def __init__(self, runner, data_dir: Path):
        self.r = runner
        self.path = Path(data_dir) / "trend.json"
        try:
            self.st = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            self.st = {}
        self.bars: dict[str, list[tuple[date, float]]] = {}
        self._bars_at: dict[str, float] = {}
        self._valid_series: dict[str, dict] = {}
        self._px_at: dict[str, float] = {}
        self._valid_try: dict[str, float] = {}
        self.busy = False

    def _save(self) -> None:
        try:
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self.st, ensure_ascii=False), encoding="utf-8")
            tmp.replace(self.path)
        except OSError as e:
            log.warning("중기 추세 상태 저장 실패: %s", e)

    def book(self, m: str) -> dict:
        x = self.st.setdefault(m, {})
        x.setdefault("mode", "paper")
        x.setdefault("share", DEFAULT_SHARE)
        x.setdefault("paper", {"cash": 0.0, "start": 0.0, "holds": {}, "rebal": "", "started": ""})
        x.setdefault("live", {"holds": {}, "flow": 0.0, "rebal": "", "since": ""})
        x.setdefault("valid", {})
        x.setdefault("bad", 0)
        x.setdefault("demoted_at", None)
        x.setdefault("why", "")
        x.setdefault("trades", [])
        x.setdefault("hist", [])
        x.setdefault("px", {})
        x.setdefault("note", "")
        return x

    # ---- 돈 ----
    def budget(self, m: str) -> float | None:
        """이 기능 몫: 총자산 × 비율 (미국은 달러로)."""
        x = self.book(m)
        nv = getattr(getattr(self.r, "assets", None), "now_view", None) or {}
        total = nv.get("total")
        if not total:
            return None
        krw = float(total) * float(x["share"])
        if m == "KR":
            return float(round(krw, -3))
        us = (getattr(self.r, "engines", {}) or {}).get("US")
        fx = getattr(us, "fx_krw", None) if us is not None else None
        return round(krw / fx, 2) if fx else None

    def value(self, m: str, mode: str | None = None) -> float:
        x = self.book(m)
        b = x[mode or x["mode"]]
        v = sum(int(q) * float(x["px"].get(s) or 0.0) for s, q in b["holds"].items())
        return v + (float(b.get("cash") or 0.0) if (mode or x["mode"]) == "paper" else 0.0)

    def min_live(self, m: str) -> float:
        """실거래 최소 몫: 정해 둔 최소와 '세 종목을 1/3씩 1주 이상' 살 수 있는 금액 중 큰 것.
        12-10: 미국은 QQQM 1주가 약 $267 라 몫 $600 이면 1/3($200)로 1주도 못 사 나스닥 몫이 비었다."""
        x = self.book(m)
        px = [float(x["px"].get(s) or 0) for s, _n, _y in UNIV[m]["risk"]]
        need = max(px) * len(px) * 1.01 if px and all(px) else 0.0
        return max(MIN_LIVE[m], need)

    def short_why(self, m: str, bud: float) -> str:
        """몫이 모자랄 때 이유 (12-10: '미국 주문가능 $900 인데 왜 모자라냐' → 몫이 어디서 나오는지 함께 적음)."""
        x = self.book(m)
        unit = (lambda v: f"{v:,.0f}원") if m == "KR" else (lambda v: f"${v:,.0f}")
        nv = getattr(getattr(self.r, "assets", None), "now_view", None) or {}
        main = (getattr(self.r, "engines", {}) or {}).get(m)
        dt = getattr(getattr(getattr(main, "s", None), "risk", None), "capital", None)
        txt = (f"이 기능 몫은 총자산 {float(nv.get('total') or 0):,.0f}원의 {x['share'] * 100:.0f}% = {unit(bud)} 이고, "
               f"세 종목을 1/3씩 1주 이상 사려면 {unit(self.min_live(m))} 이 필요해 가상 매매만 합니다")
        if dt:
            txt += f" (주문가능 중 {unit(float(dt))} 은 {'국내' if m == 'KR' else '미국'} 단타 운용 금액)"
        return txt + ". 몫을 올리면 단타 운용 금액이 그만큼 줄어듭니다"

    def reserve(self, m: str) -> float:
        """메인 단타 실거래가 남겨 둘 돈: 실거래 중이면 몫 중 아직 ETF 로 안 바꾼 만큼."""
        x = self.book(m)
        if x["mode"] != "live":
            return 0.0
        return max(0.0, float(self.budget(m) or 0.0) - self.value(m, "live"))

    def symbols(self, m: str) -> set[str]:
        u = UNIV[m]
        return {s for s, _n, _y in u["risk"]} | {u["cash"][0]}

    def names(self, m: str) -> dict[str, str]:
        u = UNIV[m]
        return {s: n for s, n, _y in u["risk"] + [u["cash"]]}

    # ---- 일봉 ----
    async def _yahoo(self, session, sym: str, rng: str) -> list[tuple[date, float]]:
        url = YAHOO_ALL.format(s=sym, t=int(time.time()) + 86400) if rng == "max" else YAHOO.format(s=sym, r=rng)
        async with session.get(url) as r:
            d = await r.json(content_type=None)
        res = d["chart"]["result"][0]
        off = int(res["meta"].get("gmtoffset") or 0)
        adj = ((res["indicators"].get("adjclose") or [{}])[0] or {}).get("adjclose")
        cl = adj or res["indicators"]["quote"][0]["close"]
        out: dict[date, float] = {}
        for t, c in zip(res["timestamp"], cl):
            if c:
                out[datetime.utcfromtimestamp(int(t) + off).date()] = float(c)
        return sorted(out.items())

    async def refresh(self, m: str, force: bool = False) -> None:
        """거래 종목 일봉 (2년, 6시간마다) · 긴 기간 검증 (일주일마다)."""
        import aiohttp
        now = time.time()
        u = UNIV[m]
        need = [(s, y) for s, _n, y in u["risk"]] + [(u["cash"][0], u["cash"][2])]
        x = self.book(m)
        do_bars = force or now - self._bars_at.get(m, 0) > DATA_EVERY_S
        vv = x["valid"] or {}
        due = now - float(vv.get("at") or 0) > VALID_EVERY_S or "rule" not in vv    # 제대로 된 검증이 아직 없으면 바로
        do_valid = force or (due and now - self._valid_try.get(m, 0) > 1800)       # 실패하면 30분 뒤 다시
        if not do_bars and not do_valid:
            return
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=30), headers={"User-Agent": "Mozilla/5.0"}) as ses:
            if do_bars:
                got = 0
                for s, y in need:
                    try:
                        self.bars[s] = await self._yahoo(ses, y, "2y")
                        got += 1
                    except Exception as e:  # noqa: BLE001 — 야후가 안 되면 토스 일봉
                        log.debug("야후 일봉 실패 %s: %r", y, e)
                        await self._toss_bars(m, s)
                # 다 받았으면 6시간 뒤, 일부라도 못 받았으면 30분 뒤 다시
                self._bars_at[m] = now if got == len(need) else now - DATA_EVERY_S + 1800
            if do_valid:
                self._valid_try[m] = now
                try:
                    ser = await self._proxy_series(ses, m)
                    v = await asyncio.to_thread(validate, m, ser)
                except Exception as e:  # noqa: BLE001
                    log.warning("%s 중기 추세 검증 자료 실패: %r", m, e)
                    return
                prev_ok = bool((x["valid"] or {}).get("ok"))
                if v.get("short") and prev_ok:
                    log.warning("%s 중기 추세 검증 자료가 모자라 지난 결과를 유지합니다", m)
                    return                                 # 자료 문제로 실거래를 내리지 않음 (30분 뒤 다시)
                x["valid"] = {k: v[k] for k in v if k in ("ok", "why", "rule", "hold", "rule5", "hold5", "from", "at")}
                if not v.get("short"):                     # 자료 부족은 '검증 실패' 횟수에 넣지 않음
                    x["bad"] = 0 if v["ok"] else int(x.get("bad") or 0) + 1
                if prev_ok != v["ok"] or force:
                    log.info("%s 중기 추세 검증: %s", m, v["why"])
                self._save()

    async def _toss_bars(self, m: str, s: str) -> None:
        main = (getattr(self.r, "engines", {}) or {}).get(m)
        fn = getattr(getattr(main, "md", None), "get_daily_candles", None)
        if fn is None:
            return
        try:
            rows = await fn(s, 200)
        except Exception:  # noqa: BLE001
            return
        if rows:
            self.bars[s] = [(r["t"].date(), float(r["c"])) for r in rows]

    async def _proxy_series(self, ses, m: str) -> dict:
        p = PROXY[m]
        out: dict[str, list[tuple[date, float]]] = {}
        fx = dict(await self._yahoo(ses, "KRW=X", "max")) if m == "KR" else {}
        for sym, splice, to_krw in p["risk"]:
            s = await self._yahoo(ses, sym, "max")
            if splice:                                   # 지수(배당 빠짐) 뒤에 실제 ETF(배당 포함)를 이어 붙임
                e = await self._yahoo(ses, splice, "max")
                if e:
                    d0, c0 = e[0]
                    base = [c for d, c in s if d <= d0]
                    if base:
                        k = c0 / base[-1]
                        s = [(d, c * k) for d, c in s if d < d0] + e
            if to_krw:
                last = None
                conv = []
                for d, c in s:
                    last = fx.get(d, last)
                    if last:
                        conv.append((d, c * last))
                s = conv
            out[sym] = s
        if p.get("cash"):
            out[p["cash"]] = await self._yahoo(ses, p["cash"], "max")
        return out

    # ---- 가격 ----
    async def _price(self, main, sym: str, side: str = "BUY") -> float | None:
        fn = getattr(main.md, "get_orderbook", None)
        if fn is not None:
            try:
                book = await fn(sym)
                if book:
                    p = book.get("ask") if side == "BUY" else book.get("bid")
                    if p:
                        return float(p)
            except Exception:  # noqa: BLE001
                pass
        lp = main.last_price(sym) if hasattr(main, "last_price") else None
        if lp:
            return float(lp)
        b = self.bars.get(sym)
        return float(b[-1][1]) if b else None

    # ---- 한 시장 점검 (1분마다) ----
    async def tick(self) -> None:
        if self.busy:
            return
        self.busy = True
        try:
            for m, main in list((getattr(self.r, "engines", {}) or {}).items()):
                if m not in UNIV:
                    continue
                try:
                    await self._tick_one(m, main)
                except Exception:  # noqa: BLE001
                    log.warning("%s 중기 추세 점검 실패", m, exc_info=True)
        finally:
            self.busy = False

    def _live_ok(self, m: str, main) -> bool:
        sh = getattr(self.r, "_shared", None)
        return bool(sh is not None and getattr(sh, "trading_enabled", False) and main.mode == "live")

    async def _tick_one(self, m: str, main) -> None:
        x = self.book(m)
        await self.refresh(m)
        now = main.clock.now().astimezone(main.tz)
        today = now.date()
        tk = today.isoformat()
        w, sig = targets(m, self.bars, today)
        x["target"], x["signal"] = w, {s: g for s, g in sig.items()}
        pb = x["paper"]
        if not pb.get("started"):                    # 처음: 가상 금액을 정해 두고 다음 주문 시간에 맞춤
            cap = self.budget(m) or PAPER_CAP[m]
            pb.update(cash=float(cap), start=float(cap), holds={}, rebal="", started=tk)
            log.info("%s 중기 추세 가상 매매 시작 (%s)", m, f"{cap:,.0f}")
        # 평가 가격 (5분마다)
        if time.time() - self._px_at.get(m, 0) > 300:
            self._px_at[m] = time.time()
            for s in self.symbols(m):
                p = await self._price(main, s, "SELL")
                if p:
                    x["px"][s] = p
        self._promote_or_demote(m, main, x, tk)
        (oh, om), (ch, cm) = WINDOW[m]
        in_win = (main.phase.value in ("TRADING", "NO_NEW_ENTRY") and (now.hour, now.minute) >= (oh, om)
                  and (now.hour, now.minute) < (ch, cm))
        mk = month_key(today)
        ready = all(sig.get(s) is not None for s, _n, _y in UNIV[m]["risk"])
        if in_win and ready:
            if pb["rebal"] != mk:
                await self._rebalance_paper(m, main, x, w, tk, mk)
            if x["mode"] == "live" and x["live"]["rebal"] != mk:
                await self._rebalance_live(m, main, x, w, tk, mk)
        if not ready:
            x["note"] = "150일 평균을 구할 일봉을 받는 중"
        # 하루 한 번 평가액 기록
        if not x["hist"] or x["hist"][-1][0] != tk:
            x["hist"].append([tk, round(self.value(m, "paper"), 2), round(self.value(m, "live"), 2)])
            x["hist"] = x["hist"][-800:]
        else:
            x["hist"][-1] = [tk, round(self.value(m, "paper"), 2), round(self.value(m, "live"), 2)]
        self._save()

    def _promote_or_demote(self, m: str, main, x: dict, tk: str) -> None:
        v = x["valid"] or {}
        bud = self.budget(m) or 0.0
        live_ok = self._live_ok(m, main)
        if x["mode"] == "paper":
            started = x["paper"].get("started") or tk
            days = _weekdays_between(started, tk)
            if not v:
                why = "긴 기간 검증 자료를 받는 중"
            elif not v.get("ok"):
                why = v.get("why") or "검증 실패"
            elif not live_ok:
                why = "메인 단타가 실거래가 아니라 가상 매매만 합니다"
            elif live_lock().on:
                why = "실거래 잠금 중이라 가상 매매만 합니다"
            elif days < PAPER_DAYS:
                why = f"가상 매매 {days}/{PAPER_DAYS}거래일 (지나면 실거래)"
            elif bud < self.min_live(m):
                why = self.short_why(m, bud)
            elif x.get("demoted_at") and _weekdays_between(x["demoted_at"], tk) < COOLDOWN_DAYS:
                why = f"실거래에서 내려온 지 {_weekdays_between(x['demoted_at'], tk)}거래일 (10일 뒤 다시 봅니다)"
            else:
                x["mode"] = "live"
                x["live"]["rebal"] = ""                   # 다음 주문 시간에 목표대로 맞춤
                x["live"]["since"] = x["live"].get("since") or tk
                why = "검증 통과 · 가상 5거래일 → 실거래"
                log.warning("%s 중기 추세 실거래로 올림 (몫 %s)", m, f"{bud:,.0f}")
                self._notify(f"[단타봇] {'국내' if m == 'KR' else '미국'} 중기 추세를 실거래로 올렸습니다 (몫 {bud:,.0f})")
            x["why"] = why
            return
        if live_ok and live_lock().on:
            held = any(int(q) > 0 for q in x["live"]["holds"].values())
            if held:                                  # 산 ETF 가 있으면 실거래로 두고 규칙대로 파는 것만 한다 (_rebalance_live)
                x["why"] = f"{LOCK_REASON}: 새로 사지 않고, 가진 ETF 는 규칙대로 팔기만 합니다"
            else:                                     # 성적 때문이 아니라서 10거래일 쉬기는 걸지 않는다
                x["mode"], x["why"] = "paper", f"{LOCK_REASON}: 가상 매매로 돌립니다"
                log.warning("%s 중기 추세 %s", m, x["why"])
            return
        reason = ""
        if not live_ok:
            reason = "메인 단타가 실거래가 아님"
        elif int(x.get("bad") or 0) >= 2:
            reason = "긴 기간 검증이 두 번 연속 실패"
        elif bud and bud < self.min_live(m) * 0.5:
            reason = "이 기능 몫이 최소 금액의 절반 아래"
        if reason:
            x["mode"] = "paper"
            x["demoted_at"] = tk
            x["why"] = f"실거래에서 가상으로 내림: {reason} (가진 ETF 는 팔지 않고 그대로 둠)"
            log.warning("%s 중기 추세 %s", m, x["why"])
            self._notify(f"[단타봇] {'국내' if m == 'KR' else '미국'} 중기 추세: {x['why']}")
        else:
            x["why"] = "실거래 중 · " + (v.get("why") or "")

    def _notify(self, text: str) -> None:
        fn = getattr(self.r, "_tg_send", None)
        if fn is not None:
            try:
                spawn(fn("TREND", [text]))
            except Exception:  # noqa: BLE001
                pass

    async def _prices(self, main, m: str, orders_or_syms) -> dict[str, float]:
        out = {}
        for s in self.symbols(m):
            p = await self._price(main, s, "BUY")
            if p:
                out[s] = p
        return out

    async def _rebalance_paper(self, m: str, main, x: dict, w: dict, tk: str, mk: str) -> None:
        pb = x["paper"]
        px = await self._prices(main, m, None)
        if len(px) < len(self.symbols(m)):
            x["note"] = "가격을 못 받아 다음 점검에 다시"
            return
        x["px"].update(px)
        budget = float(pb["cash"]) + sum(int(q) * px.get(s, 0.0) for s, q in pb["holds"].items())
        orders = plan_orders(w, budget, {s: int(q) for s, q in pb["holds"].items()}, px)
        fee = FEE[m]
        names = self.names(m)
        done = []
        for s, side, q in orders:
            p = px[s]
            if side == "SELL":
                pb["cash"] = float(pb["cash"]) + q * p * (1 - fee)
                pb["holds"][s] = int(pb["holds"].get(s, 0)) - q
            else:
                q = min(q, int(float(pb["cash"]) // (p * (1 + fee))))
                if q <= 0:
                    continue
                pb["cash"] = float(pb["cash"]) - q * p * (1 + fee)
                pb["holds"][s] = int(pb["holds"].get(s, 0)) + q
            done.append(f"{names.get(s, s)} {'매도' if side == 'SELL' else '매수'} {q}주")
            x["trades"] = (x["trades"] + [[tk, "paper", s, side, q, p]])[-300:]
        pb["holds"] = {s: q for s, q in pb["holds"].items() if q > 0}
        pb["rebal"] = mk
        x["note"] = f"{tk} 가상 맞춤: " + (" · ".join(done) if done else "바꿀 것 없음")
        main.log("info", f"중기 추세(가상): {x['note']}", "save")

    async def _rebalance_live(self, m: str, main, x: dict, w: dict, tk: str, mk: str) -> None:
        lb = x["live"]
        locked = live_lock().on
        if locked and lb.get("lock_rebal") == mk:     # 잠금 중 이번 달 팔 것은 다 봤다 (잠금을 풀면 그때 마저 맞춤)
            return
        bud = self.budget(m)
        if not bud:
            x["note"] = "총자산을 아직 몰라 실거래 맞춤을 미룸"
            return
        if main.risk.manual_pause or not main.risk.armed:
            x["note"] = "자동 매매가 꺼져 있어 실거래 맞춤을 기다리는 중"
            return
        px = await self._prices(main, m, None)
        if len(px) < len(self.symbols(m)):
            x["note"] = "가격을 못 받아 다음 점검에 다시"
            return
        x["px"].update(px)
        try:
            real = {h.symbol: int(h.qty) for h in await main.trading.get_holdings(market=m)}
        except Exception as e:  # noqa: BLE001
            x["note"] = f"보유 조회 실패 ({e!r}), 다음 점검에 다시"
            return
        holds = {s: min(int(q), real.get(s, 0)) for s, q in lb["holds"].items()}   # 직접 판 만큼은 빼고
        orders = plan_orders(w, bud, holds, px)
        names = self.names(m)
        done, fail = [], []
        if locked:                                    # 파는 것만
            orders = [o for o in orders if o[1] == "SELL"]
        for s, side, q in orders:
            if side == "BUY":
                try:
                    bp = await main.trading.get_buying_power(market=m)
                except Exception:  # noqa: BLE001
                    bp = 0.0
                q = min(q, int(max(0.0, bp) // (px[s] * 1.01)))
                if q <= 0:
                    fail.append(f"{names.get(s, s)} 주문가능 부족")
                    continue
            got, p, fees, why = await main.lane_trade(s, side, q, px[s], "trd")
            if got > 0:
                holds[s] = holds.get(s, 0) + (got if side == "BUY" else -got)
                lb["flow"] = float(lb.get("flow") or 0.0) + (got * p + fees if side == "BUY" else -(got * p - fees))
                done.append(f"{names.get(s, s)} {'매도' if side == 'SELL' else '매수'} {got}주")
                x["trades"] = (x["trades"] + [[tk, "live", s, side, got, p]])[-300:]
                main.notifier.fire("SAVE", f"중기 추세: {names.get(s, s)} {got}주 {'매도' if side == 'SELL' else '매수'}", 0)
            elif why:
                fail.append(f"{names.get(s, s)} {why}")
        lb["holds"] = {s: q for s, q in holds.items() if q > 0}
        if not fail:
            lb["lock_rebal" if locked else "rebal"] = mk
        x["note"] = f"{tk} 실거래 맞춤: " + (" · ".join(done) if done else "바꿀 것 없음") + (f" · 못 한 것: {' · '.join(fail)}" if fail else "")
        main.log("info", f"중기 추세: {x['note']}", "save")

    # ---- 화면 ----
    def view(self, m: str) -> dict:
        x = self.book(m)
        names = self.names(m)
        pb, lb = x["paper"], x["live"]
        pv = self.value(m, "paper")
        lv = self.value(m, "live")
        items = []
        for s, nm in names.items():
            g = (x.get("signal") or {}).get(s)
            items.append({"symbol": s, "name": nm, "weight": (x.get("target") or {}).get(s, 0.0),
                          "above": g.get("above") if g else None, "gap": g.get("gap") if g else None,
                          "paper": int(pb["holds"].get(s, 0)), "live": int(lb["holds"].get(s, 0)), "px": x["px"].get(s)})
        today = date.today()
        nxt = (today.replace(day=1) + timedelta(days=32)).replace(day=1)
        return {"market": m, "mode": x["mode"], "share": x["share"], "budget": self.budget(m), "why": x["why"], "note": x["note"],
                "valid": x["valid"], "items": items, "paper_value": pv, "paper_start": pb.get("start") or 0.0,
                "paper_started": pb.get("started"), "live_value": lv, "live_flow": lb.get("flow") or 0.0,
                "live_since": lb.get("since"), "rebal": (lb if x["mode"] == "live" else pb).get("rebal"),
                "next": nxt.isoformat(), "trades": x["trades"][-40:][::-1], "hist": x["hist"][-400:],
                "min_live": self.min_live(m), "ma": MA_DAYS}

    def set_share(self, m: str, share: float) -> dict:
        if not 0.02 <= share <= 0.5:
            return {"ok": False, "msg": "2%~50% 사이로 정해 주세요"}
        self.book(m)["share"] = float(share)
        self._save()
        return {"ok": True, "msg": f"총자산의 {share * 100:.0f}% 로 바꿨습니다 (다음 맞춤부터)"}
