"""밤사이 보유 (국내): 종가 단일가(15:20~15:30)에 KODEX 200 을 사서 다음 거래일 시가(08:40~09:00 단일가)에 판다.
낮(09:00~15:20)에는 그 돈을 단타가 쓰므로 단타 수익에 더해지는 구조.

근거 (research/midterm/overnight.py, 야후 일봉 시가·종가)
- 국내 지수 ETF 는 10년 넘게 밤사이(종가→다음 날 시가) +, 장중(시가→종가) −.
- KODEX 200, 2018~: 밤사이만 연 +9.8% · 최대 하락 -29% (그냥 보유 +11.2% · -51%), 150일선 위일 때만 +11.4% · -17%.
- 비용에 매우 민감: 동시호가 체결(수수료 0.03%)이면 위 수치, 0.05% 면 절반 아래로 → 체결이 단일가로 되는지가 핵심.

운영 (가상 → 실거래)
- 가상: 15:2x 의 현재가로 사고 다음 날 09:00 직후 첫 가격으로 판 것으로 기록.
- 검증 (매주): ① 토스 일봉 시가·종가와 야후가 최근 60거래일에서 0.1% 안으로 맞는가 (야후 긴 기록을 믿어도 되나)
  ② 2012년부터 '150일선 위일 때만 밤사이' 가 연 +5% 이상 · 최대 하락이 그냥 보유보다 10%p 이상 작음 · 최근 3년도 이익.
- 올리는 조건: 검증 통과 · 메인 단타 실거래 · 가상 5거래일에 왕복 3번 이상 · 몫 30만원 이상 · 내려온 지 10일 지남.
- 내리는 조건: 메인이 실거래 아님 · 검증 두 번 연속 실패 · 실제 체결가가 단일가 기준가와 평균 0.1% 넘게 어긋남 (3회 이상).
  내릴 때 들고 있는 것은 다음 날 시가에 정리한다 (밤사이 보유는 하룻밤만 들기 때문).
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from datetime import date, datetime
from pathlib import Path

from core.live_lock import REASON as LOCK_REASON, live_lock
from core.tasks import spawn
from execution.trend import _stats, _weekdays_between

log = logging.getLogger("overnight")

SYM, NAME, YSYM = "069500", "KODEX 200", "069500.KS"
MA_DAYS = 150
DEFAULT_SHARE = 0.30
MIN_LIVE = 300_000.0
COST = 0.0003                    # 동시호가 체결 · 수수료 0.015% × 2 (ETF 거래세 없음)
PAPER_DAYS, PAPER_TRIPS = 5, 3
COOLDOWN_DAYS = 10
SLIP_MAX, SLIP_N = 0.001, 3
VALID_EVERY_S = 7 * 86400
YAHOO_ALL = "https://query1.finance.yahoo.com/v8/finance/chart/{s}?interval=1d&period1=0&period2={t}"


# ------------------------------------------------------------------ 계산
def backtest(rows: list[tuple[date, float, float]], start: str = "2012-01-01", ma: int = MA_DAYS,
             cost: float = COST) -> dict:
    """rows: (날짜, 시가, 종가). 150일선 위인 날 종가에 사서 다음 날 시가에 판 일별 수익과 그냥 보유."""
    closes = [c for _d, _o, c in rows]
    rule, hold, days = [], [], []
    for i in range(1, len(rows)):
        d = rows[i][0]
        if d.isoformat() < start:
            continue
        p = i - 1
        win = closes[max(0, p - ma + 1): p + 1]
        on = len(win) >= ma and closes[p] > sum(win) / len(win)
        rule.append((rows[i][1] / closes[p] - 1 - cost) if on else 0.0)
        hold.append(closes[i] / closes[p] - 1)
        days.append(d)
    return {"days": days, "rule": rule, "hold": hold}


def consistency(yahoo: list[tuple[date, float, float]], toss: list[tuple[date, float, float]], n: int = 60) -> dict:
    """같은 날 시가·종가 차이 (야후 긴 기록을 믿어도 되나). 반환: 비교한 날 수, 평균 차이."""
    ty = {d: (o, c) for d, o, c in yahoo}
    diffs = []
    for d, o, c in toss[-n:]:
        if d in ty and o and c:
            yo, yc = ty[d]
            diffs.append(max(abs(yo / o - 1), abs(yc / c - 1)))
    return {"n": len(diffs), "avg": sum(diffs) / len(diffs) if diffs else None}


def validate(yahoo: list[tuple[date, float, float]], toss: list[tuple[date, float, float]]) -> dict:
    cons = consistency(yahoo, toss)
    if cons["n"] < 20:
        return {"ok": False, "short": True, "why": "토스 일봉으로 야후 시가·종가를 맞춰 볼 날이 부족합니다", "at": 0.0}
    if cons["avg"] > 0.001:
        return {"ok": False, "why": f"야후와 토스 시가·종가가 평균 {cons['avg'] * 100:.2f}% 어긋나 긴 기록을 믿기 어렵습니다",
                "cons": cons, "at": time.time()}
    bt = backtest(yahoo)
    if len(bt["rule"]) < 252 * 5:
        return {"ok": False, "short": True, "why": "검증할 일봉이 부족합니다", "at": 0.0}
    r, h = _stats(bt["rule"]), _stats(bt["hold"])
    r3 = _stats(bt["rule"][-252 * 3:])
    ok = r["cagr"] > 0.05 and r["mdd"] > h["mdd"] + 0.10 and r3["cagr"] > 0
    why = (f"{bt['days'][0].year}년부터 연 {r['cagr'] * 100:+.1f}% · 최대 하락 {r['mdd'] * 100:.0f}% (그냥 보유 연 "
           f"{h['cagr'] * 100:+.1f}% · {h['mdd'] * 100:.0f}%), 최근 3년 연 {r3['cagr'] * 100:+.1f}% · 토스와 야후 차이 "
           f"평균 {cons['avg'] * 100:.3f}% ({cons['n']}일)")
    return {"ok": ok, "why": why if ok else "검증 실패: " + why, "rule": r, "hold": h, "rule3": r3, "cons": cons,
            "at": time.time()}


def above_ma(closes: list[float], last: float, ma: int = MA_DAYS) -> tuple[bool | None, float | None]:
    """오늘 종가(≈ 지금 가격)가 오늘까지 150일 평균 위인가."""
    win = (closes + [last])[-ma:]
    if len(win) < ma:
        return None, None
    m = sum(win) / ma
    return last > m, last / m - 1


# ------------------------------------------------------------------ 운영
# 12-10: 코스닥150 도 같은 밤사이 패턴 (2016~ 밤사이+150일선 연 +7.6% · -21%, 그냥 보유 +0.7% · -58%) → 두 번째 종목.
# KODEX 200 과 따로 검증·가상 매매를 거친다
KQ = {"sym": "229200", "name": "KODEX 코스닥150", "ysym": "229200.KS", "file": "overnight_kq.json", "share": 0.15}


class OvernightSleeve:
    def __init__(self, runner, data_dir: Path, sym: str = SYM, name: str = NAME, ysym: str = YSYM,
                 file: str = "overnight.json", share: float = DEFAULT_SHARE):
        self.r = runner
        self.sym, self.name, self.ysym = sym, name, ysym
        self.path = Path(data_dir) / file
        try:
            self.st = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            self.st = {}
        self.st.setdefault("mode", "paper")
        self.st.setdefault("share", share)
        self.st.setdefault("paper", {"cash": 0.0, "start": 0.0, "qty": 0, "entry": 0.0, "entry_day": "", "started": ""})
        self.st.setdefault("live", {"qty": 0, "entry": 0.0, "entry_day": "", "flow": 0.0, "since": "", "pnl": 0.0})
        for k, v in (("valid", {}), ("bad", 0), ("demoted_at", None), ("why", ""), ("note", ""), ("trades", []),
                     ("slip", []), ("fails", 0), ("preopen_ok", True), ("hist", []), ("sig", {})):
            self.st.setdefault(k, v)
        self.closes: list[float] = []
        self._data_at = 0.0
        self._valid_try = 0.0
        self.busy = False

    def _save(self) -> None:
        try:
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self.st, ensure_ascii=False), encoding="utf-8")
            tmp.replace(self.path)
        except OSError as e:
            log.warning("밤사이 보유 상태 저장 실패: %s", e)

    def budget(self) -> float | None:
        nv = getattr(getattr(self.r, "assets", None), "now_view", None) or {}
        total = nv.get("total")
        return float(round(float(total) * float(self.st["share"]), -3)) if total else None

    def round_trips(self) -> int:
        return sum(1 for t in self.st["trades"] if t[1] == "paper" and t[3] == "SELL")

    # ---- 자료 ----
    async def _yahoo(self) -> list[tuple[date, float, float]]:
        import aiohttp
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=30), headers={"User-Agent": "Mozilla/5.0"}) as ses:
            async with ses.get(YAHOO_ALL.format(s=self.ysym, t=int(time.time()) + 86400)) as r:
                d = await r.json(content_type=None)
        res = d["chart"]["result"][0]
        off = int(res["meta"].get("gmtoffset") or 0)
        q = res["indicators"]["quote"][0]
        out = {}
        for t, o, c in zip(res["timestamp"], q["open"], q["close"]):
            if o and c:
                out[datetime.utcfromtimestamp(int(t) + off).date()] = (float(o), float(c))
        return [(d, o, c) for d, (o, c) in sorted(out.items())]

    async def _toss(self, main) -> list[tuple[date, float, float]]:
        fn = getattr(getattr(main, "md", None), "get_daily_candles", None)
        if fn is None:
            return []
        rows = await fn(self.sym, 120)
        return [(r["t"].date(), float(r["o"]), float(r["c"])) for r in rows or [] if r.get("o") and r.get("c")]

    async def refresh(self, main, force: bool = False) -> None:
        now = time.time()
        vv = self.st["valid"] or {}
        due = now - float(vv.get("at") or 0) > VALID_EVERY_S or "rule" not in vv
        need_data = force or now - self._data_at > 6 * 3600 or (due and now - self._valid_try > 1800)
        if not need_data:
            return
        self._valid_try = now
        try:
            y = await self._yahoo()
        except Exception as e:  # noqa: BLE001
            log.debug("밤사이 보유 야후 일봉 실패: %r", e)
            y = []
        try:
            t = await self._toss(main)
        except Exception as e:  # noqa: BLE001
            log.debug("밤사이 보유 토스 일봉 실패: %r", e)
            t = []
        src = y or t
        if src:
            today = main.clock.now().astimezone(main.tz).date()
            self.closes = [c for d, _o, c in src if d < today]
            self._data_at = now
        if (force or due) and y:
            v = await asyncio.to_thread(validate, y, t)
            prev = bool(vv.get("ok"))
            if v.get("short") and prev:
                return
            self.st["valid"] = {k: v[k] for k in v if k in ("ok", "why", "rule", "hold", "rule3", "cons", "at")}
            if not v.get("short"):
                self.st["bad"] = 0 if v["ok"] else int(self.st["bad"]) + 1
            if prev != v["ok"] or force:
                log.info("밤사이 보유 %s 검증: %s", self.name, v["why"])
            self._save()

    # ---- 점검 (1분마다) ----
    async def tick(self) -> None:
        main = (getattr(self.r, "engines", {}) or {}).get("KR")
        if main is None or self.busy:
            return
        self.busy = True
        try:
            await self._tick(main)
        except Exception:  # noqa: BLE001
            log.warning("밤사이 보유 점검 실패", exc_info=True)
        finally:
            self.busy = False

    def _live_ok(self, main) -> bool:
        sh = getattr(self.r, "_shared", None)
        return bool(sh is not None and getattr(sh, "trading_enabled", False) and main.mode == "live")

    async def _tick(self, main) -> None:
        await self.refresh(main)
        x = self.st
        now = main.clock.now().astimezone(main.tz)
        tk = now.date().isoformat()
        hm = (now.hour, now.minute)
        ph = main.phase.value
        pb, lb = x["paper"], x["live"]
        if not pb.get("started"):
            cap = self.budget() or 2_000_000.0
            pb.update(cash=cap, start=cap, qty=0, entry=0.0, entry_day="", started=tk)
            log.info("밤사이 보유 %s 가상 매매 시작 (%s)", self.name, f"{cap:,.0f}")
        self._promote_or_demote(main, tk)
        # 아침: 어제 산 것 팔기 (단일가 08:45~08:58, 안 되면 09:00 직후)
        sell_paper = pb["qty"] and pb["entry_day"] and pb["entry_day"] < tk
        sell_live = lb["qty"] and lb["entry_day"] and lb["entry_day"] < tk
        if (sell_paper or sell_live) and ph in ("PREOPEN", "OPENING", "TRADING"):
            if sell_live and ((ph == "PREOPEN" and hm >= (8, 45) and x["preopen_ok"]) or ph in ("OPENING", "TRADING")):
                await self._sell_live(main, tk, preopen=(ph == "PREOPEN"))
            if sell_paper and ph in ("OPENING", "TRADING"):
                p = await self._px(main, "SELL")
                if p:
                    pb["cash"] = float(pb["cash"]) + pb["qty"] * p * (1 - COST / 2)
                    ret = p / float(pb["entry"]) - 1 - COST
                    x["trades"] = (x["trades"] + [[tk, "paper", self.sym, "SELL", pb["qty"], p, round(ret, 5)]])[-400:]
                    x["note"] = f"{tk} 가상: 시가 {p:,.0f}원에 {pb['qty']}주 팜 ({ret * 100:+.2f}%)"
                    pb.update(qty=0, entry=0.0, entry_day="")
        # 저녁: 종가 단일가에 사기 (15:21~15:27)
        if ph == "CLOSING_AUCTION" and (15, 21) <= hm <= (15, 27):
            last = await self._px(main, "BUY")
            if last and len(self.closes) >= MA_DAYS - 1:
                up, gap = above_ma(self.closes, last)
                x["sig"] = {"day": tk, "above": up, "gap": gap, "px": last}
                if up and not pb["qty"] and pb.get("entry_day") != tk:
                    q = int(float(pb["cash"]) // (last * (1 + COST)))
                    if q > 0:
                        pb["cash"] = float(pb["cash"]) - q * last * (1 + COST / 2)
                        pb.update(qty=q, entry=last, entry_day=tk)
                        x["trades"] = (x["trades"] + [[tk, "paper", self.sym, "BUY", q, last, None]])[-400:]
                        x["note"] = f"{tk} 가상: 종가 무렵 {last:,.0f}원에 {q}주 삼 (150일선 {gap * 100:+.1f}%)"
                elif up is False:
                    x["note"] = f"{tk} 150일 평균 아래 ({gap * 100:+.1f}%) → 오늘 밤은 쉼"
                if x["mode"] == "live" and up and not lb["qty"] and lb.get("entry_day") != tk:
                    await self._buy_live(main, tk, last)
        # 하루 한 번 평가액
        v = self.value()
        if not x["hist"] or x["hist"][-1][0] != tk:
            x["hist"] = (x["hist"] + [[tk, round(v, 0)]])[-800:]
        else:
            x["hist"][-1] = [tk, round(v, 0)]
        self._save()

    async def _px(self, main, side: str) -> float | None:
        p = main.last_price(self.sym) if hasattr(main, "last_price") else None
        if p:
            return float(p)
        fn = getattr(getattr(main, "md", None), "get_orderbook", None)
        try:
            ob = await fn(self.sym) if fn else None
            v = (ob or {}).get("ask" if side == "BUY" else "bid")
            return float(v) if v else None
        except Exception:  # noqa: BLE001
            return None

    def value(self) -> float:
        pb = self.st["paper"]
        return float(pb["cash"]) + int(pb["qty"]) * float(pb["entry"] or 0)

    def reserve(self) -> float:
        """메인 단타는 밤사이 실거래 몫을 남겨 두지 않는다 (낮에는 같은 돈을 단타가 씀). 늘 0."""
        return 0.0

    async def _buy_live(self, main, tk: str, ref: float) -> None:
        x, lb = self.st, self.st["live"]
        if live_lock().on:
            x["note"] = "실거래 잠금 중이라 실제로는 사지 않음"
            return
        if main.risk.manual_pause or not main.risk.armed:
            x["note"] = "자동 매매가 꺼져 있어 오늘 밤은 쉼"
            return
        bud = self.budget() or 0.0
        try:
            bp = await main.trading.get_buying_power(market="KR")
        except Exception:  # noqa: BLE001
            bp = 0.0
        q = int(min(bud, max(0.0, bp) * 0.97) // (ref * 1.01))
        if q <= 0:
            x["note"] = f"주문가능 {bp:,.0f}원으로 살 수 없어 오늘 밤은 쉼"
            return
        lb["entry_day"] = tk                       # 실패해도 오늘 다시 시도하지 않음
        got, px, fees, why = await main.lane_trade(self.sym, "BUY", q, ref, "ovn", wait_s=660)
        if got > 0:
            lb.update(qty=got, entry=px)
            lb["flow"] = float(lb.get("flow") or 0) + got * px + fees
            x["fails"] = 0
            x["trades"] = (x["trades"] + [[tk, "live", self.sym, "BUY", got, px, None]])[-400:]
            x["note"] = f"{tk} 종가 단일가 {px:,.0f}원에 {got}주 삼"
            main.log("info", f"밤사이 보유 {self.name}: {x['note']}", "save")
        else:
            x["fails"] = int(x["fails"]) + 1
            x["note"] = f"{tk} 종가 매수 실패: {why}"
            main.log("warn", f"밤사이 보유 {self.name}: {x['note']}", "save")

    async def _sell_live(self, main, tk: str, preopen: bool) -> None:
        x, lb = self.st, self.st["live"]
        try:
            real = {h.symbol: int(h.qty) for h in await main.trading.get_holdings(market="KR")}
        except Exception:  # noqa: BLE001
            return
        q = min(int(lb["qty"]), real.get(self.sym, 0))
        if q <= 0:
            lb.update(qty=0, entry=0.0, entry_day="")
            x["note"] = f"{tk} 팔 수량이 계좌에 없어 기록만 정리 (직접 판 것으로 봄)"
            return
        ref = await self._px(main, "SELL")
        got, px, fees, why = await main.lane_trade(self.sym, "SELL", q, ref or float(lb["entry"]), "ovn", wait_s=660 if preopen else 30)
        if got <= 0:
            if preopen:
                x["preopen_ok"] = False                # 장전 단일가 주문을 안 받으면 다음부터 09:00 직후에
                x["note"] = f"{tk} 장전 단일가 매도가 안 돼 09:00 직후에 팝니다 ({why})"
            else:
                x["fails"] = int(x["fails"]) + 1
                x["note"] = f"{tk} 시가 매도 실패: {why}"
            main.log("warn", f"밤사이 보유 {self.name}: {x['note']}", "save")
            return
        ret = px / float(lb["entry"]) - 1 if lb["entry"] else 0.0
        lb["flow"] = float(lb.get("flow") or 0) - (got * px - fees)
        lb["pnl"] = float(lb.get("pnl") or 0) + got * (px - float(lb["entry"])) - fees
        x["trades"] = (x["trades"] + [[tk, "live", self.sym, "SELL", got, px, round(ret, 5)]])[-400:]
        # 체결가가 단일가 기준(가상 기록과 같은 시가)과 얼마나 어긋났나
        pp = [t for t in x["trades"] if t[0] == tk and t[1] == "paper" and t[3] == "SELL"]
        if pp:
            x["slip"] = (x["slip"] + [abs(px / pp[-1][5] - 1)])[-10:]
        lb.update(qty=max(0, int(lb["qty"]) - got), entry=0.0 if got >= q else lb["entry"], entry_day="" if got >= q else lb["entry_day"])
        x["note"] = f"{tk} 시가 {px:,.0f}원에 {got}주 팜 ({ret * 100:+.2f}%)"
        main.log("info", f"밤사이 보유 {self.name}: {x['note']}", "save")

    def _promote_or_demote(self, main, tk: str) -> None:
        x = self.st
        v = x["valid"] or {}
        bud = self.budget() or 0.0
        live_ok = self._live_ok(main)
        if x["mode"] == "paper":
            days = _weekdays_between(x["paper"].get("started") or tk, tk)
            trips = self.round_trips()
            if not v:
                why = "토스·야후 일봉으로 검증하는 중"
            elif not v.get("ok"):
                why = v.get("why") or "검증 실패"
            elif not live_ok:
                why = "메인 단타가 실거래가 아니라 가상 매매만 합니다"
            elif live_lock().on:
                why = "실거래 잠금 중이라 가상 매매만 합니다"
            elif days < PAPER_DAYS or trips < PAPER_TRIPS:
                why = f"가상 매매 {days}/{PAPER_DAYS}거래일 · 왕복 {trips}/{PAPER_TRIPS}번 (채우면 실거래)"
            elif bud < MIN_LIVE:
                why = f"몫 {bud:,.0f}원이 최소 {MIN_LIVE:,.0f}원보다 적어 가상 매매만 합니다"
            elif x.get("demoted_at") and _weekdays_between(x["demoted_at"], tk) < COOLDOWN_DAYS:
                why = "실거래에서 내려온 지 10거래일이 안 됨"
            else:
                x["mode"] = "live"
                x["live"]["since"] = x["live"].get("since") or tk
                x["slip"], x["fails"] = [], 0
                why = "검증 통과 · 가상 5거래일 → 실거래"
                log.warning("밤사이 보유 %s 실거래로 올림 (몫 %s)", self.name, f"{bud:,.0f}")
                fn = getattr(self.r, "_tg_send", None)
                if fn is not None:
                    spawn(fn("OVN", [f"[단타봇] 밤사이 보유({self.name})를 실거래로 올렸습니다 (몫 {bud:,.0f}원)"]))
            x["why"] = why
            return
        reason = ""
        sl = x["slip"]
        if live_ok and live_lock().on:
            # 성적 때문이 아니라서 10거래일 쉬기는 걸지 않는다. 들고 있는 것은 아래 규칙대로 다음 시가에 판다
            x["mode"] = "paper"
            x["why"] = f"{LOCK_REASON}: 가상 매매로 돌립니다" + (" (들고 있는 것은 다음 시가에 정리)" if x["live"]["qty"] else "")
            log.warning("밤사이 보유 %s %s", self.name, x["why"])
            return
        if not live_ok:
            reason = "메인 단타가 실거래가 아님"
        elif int(x["bad"]) >= 2:
            reason = "검증이 두 번 연속 실패"
        elif len(sl) >= SLIP_N and sum(sl[-SLIP_N:]) / SLIP_N > SLIP_MAX:
            reason = f"실제 체결가가 단일가와 평균 {sum(sl[-SLIP_N:]) / SLIP_N * 100:.2f}% 어긋남"
        elif int(x["fails"]) >= 3:
            reason = "주문이 세 번 연속 실패"
        if reason:
            x["mode"] = "paper"
            x["demoted_at"] = tk
            x["why"] = f"실거래에서 가상으로 내림: {reason}" + (" (들고 있는 것은 다음 시가에 정리)" if x["live"]["qty"] else "")
            log.warning("밤사이 보유 %s %s", self.name, x["why"])
        else:
            x["why"] = "실거래 중 · " + (v.get("why") or "")

    def view(self) -> dict:
        x = self.st
        pb, lb = x["paper"], x["live"]
        return {"mode": x["mode"], "share": x["share"], "budget": self.budget(), "why": x["why"], "note": x["note"],
                "valid": x["valid"], "sig": x["sig"], "paper_value": self.value(), "paper_start": pb.get("start") or 0.0,
                "paper_qty": pb["qty"], "live_qty": lb["qty"], "live_pnl": lb.get("pnl") or 0.0, "trips": self.round_trips(),
                "trades": x["trades"][-30:][::-1], "name": self.name, "symbol": self.sym}

    def set_share(self, share: float) -> dict:
        if not 0.05 <= share <= 0.9:
            return {"ok": False, "msg": "5%~90% 사이로 정해 주세요"}
        self.st["share"] = float(share)
        self._save()
        return {"ok": True, "msg": f"총자산의 {share * 100:.0f}% 로 바꿨습니다 (다음 매수부터)"}
