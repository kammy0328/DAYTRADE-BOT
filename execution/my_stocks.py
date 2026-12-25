"""내 주식 지킴이 (12-11 요청): 사용자가 토스에서 직접 산 주식의 수익률을 보여 주고,
- 손절선 아래로 내려가면 '손절할까요?'
- 익절선(평균 대비) 위로 오르거나 오늘 하루 크게 오르면 '팔까요?'
를 텔레그램과 프로그램에서 묻는다. 사용자가 확인해야만 판다 (텔레그램은 두 번 눌러야 실행).

- 대상: 계좌 보유 중 사용자 몫(봇이 산 수량 제외) · 장기 모으기·중기 추세·밤사이 보유·동전주 종목은 제외
- 손절선: 평균단가 대비 기본 -10% · 익절선: +20% · 지금 급등: 최근 30분 저점 대비 +5% (각각 0 이면 끔, 종목별로도 바꿀 수 있음)
  급등 알림은 내 평균단가보다 위(수익)일 때만 (12-11: 손실 중인데 '오늘 급등'으로 빨갛게 뜨던 문제)
- 같은 종목·같은 종류는 하루 한 번만 묻는다. '오늘은 보류/계속 보유'를 누르면 그날은 다시 묻지 않음
- 정규장에서만 주문 (시장가). 판 수량은 사용자 주식(기준 보유)에서 빠진다
- 매도 여부는 사용자가 정한다 (알림은 판단 자료일 뿐 권유가 아님)
"""
from __future__ import annotations

import logging
import time

from core.repeat_log import first_warn

log = logging.getLogger("my_stocks")

DEFAULT_STOP = 0.10
DEFAULT_TP = 0.20
DEFAULT_SPIKE = 0.05       # 최근 30분 저점 대비
RUN_MIN = 30
ASK_TTL_S = 3600            # 묻고 한 시간 안에 답이 없으면 화면 표시만 (같은 날 다시 묻지는 않음)
DEFAULTS = {"stop_pct": DEFAULT_STOP, "tp_pct": DEFAULT_TP, "run_pct": DEFAULT_SPIKE}


class MyStocks:
    def __init__(self, eng):
        self.e = eng
        st = eng.db.kv_get("my_stocks", {}) or {}
        self.st = {**DEFAULTS, "per": {}, "ask": {}, "sold": [], **st}
        if "hidden" not in self.st:
            # 12-14 사용자 요청: 셀리나 호스피탈리티(SLNAF, 2024년에 산 장외 종목)는 알림·목록·텔레그램에서 뺀다
            self.st["hidden"] = ["SLNAF"] if getattr(eng, "market", "") == "US" else []
        self.propose = None      # main 이 넣어 줌: async (text, accept, decline, decline_label, key, accept_label) -> bool
        self.rows: list[dict] = []
        self.busy: set[str] = set()
        self.prev: dict[str, tuple[str, float]] = {}     # 종목 → (날짜, 전일 종가): 화면의 '오늘 등락' 표시용
        self.runs: dict[str, tuple[float, float, float]] = {}   # 종목 → (조회 시각, 최근 30분 저점, 30분 상승률)
        self.sigs: dict[str, tuple[float, dict]] = {}           # 종목 → (계산 시각, 차트 손절 판단)
        self.daily: dict[str, tuple[str, list]] = {}            # 종목 → (날짜, 일봉 200개)

    # ------------------------------------------------------------------ 계산
    def save(self) -> None:
        self.e.db.kv_set("my_stocks", self.st)

    def managed(self) -> set[str]:
        """프로그램이 따로 관리하는 종목 (여기서 다루지 않음)."""
        out = set(getattr(self.e, "trend_syms", set()) or set()) | set(getattr(self.e, "managed_extra", set()) or set())
        sv = getattr(self.e, "saver", None)
        if sv is not None:
            out |= {i["symbol"] for i in (sv.view().get("basket") or [])}
        try:                                     # 동전주 실거래 탭이 표시한 종목
            from execution.claims import MAIN, claims
            out |= set(claims().others(MAIN, self.e.market) or ())
        except Exception:  # noqa: BLE001
            pass
        return out

    def pct(self, sym: str, key: str) -> float:
        v = (self.st.get("per") or {}).get(sym, {}).get(key)
        return float(self.st.get(key, DEFAULTS[key]) if v is None else v)

    def stop_pct(self, sym: str) -> float:
        return self.pct(sym, "stop_pct")

    def _ask(self, sym: str, kind: str) -> dict:
        k = sym if kind == "stop" else f"{kind}:{sym}"           # 손절은 예전 저장 형식 그대로
        a = (self.st.get("ask") or {}).get(k) or {}
        return a if a.get("day") == self._day() else {}

    def _set_ask(self, sym: str, kind: str, state: str, **kw) -> None:
        k = sym if kind == "stop" else f"{kind}:{sym}"
        self.st.setdefault("ask", {})[k] = {"day": self._day(), "state": state, "at": time.time(), **kw}
        self.save()

    def _up_kind(self, pct: float, run_chg, tp: float, kp: float) -> str | None:
        if tp > 0 and pct >= tp:
            return "tp"
        if kp > 0 and pct > 0 and run_chg is not None and run_chg >= kp:     # 지금 급등 + 내 평균단가보다 위
            return "spike"
        return None

    def _run(self, sym: str, last: float) -> tuple[float | None, float | None]:
        """(최근 30분 상승률, 30분 저점). 3분 넘게 묵은 값은 쓰지 않음."""
        rv = self.runs.get(sym)
        if not rv or time.time() - rv[0] > 180 or not rv[1]:
            return None, None
        low = min(rv[1], last)
        return last / low - 1, low

    def refresh(self, holds) -> list[dict]:
        """잔고 조회 결과로 사용자 몫 목록을 만든다."""
        bot = self.e.pf.positions
        skip = self.managed()
        rows = []
        hidden = set(self.st.get("hidden") or [])
        self.names = {**getattr(self, "names", {}), **{h.symbol: h.name for h in holds or [] if h.symbol in hidden}}
        for h in holds or []:
            if h.symbol in skip or h.symbol in hidden:
                continue
            q = int(h.qty) - (bot[h.symbol].qty if h.symbol in bot else 0)
            q = min(q, int(self.e.pf.baseline.get(h.symbol, q)))
            if q <= 0 or not h.avg_price:
                continue
            sym = h.symbol
            last = float(self.e.last_price(sym) or h.last_price or h.avg_price)
            sp, tp, kp = self.pct(sym, "stop_pct"), self.pct(sym, "tp_pct"), self.pct(sym, "run_pct")
            stop = h.avg_price * (1 - sp) if sp > 0 else 0.0
            pv = self.prev.get(sym)
            day_chg = (last / pv[1] - 1) if pv and pv[0] == self._day() and pv[1] else None
            pct = last / h.avg_price - 1
            below = bool(stop and last <= stop)
            run_chg, run_low = self._run(sym, last)
            fl = self._my_fills(sym)
            up = None if below else self._up_kind(pct, run_chg, tp, kp)
            a_stop, a_up = self._ask(sym, "stop"), (self._ask(sym, up) if up else {})
            rows.append({"symbol": sym, "name": h.name or self.e.scanner.name(sym), "qty": q,
                         "avg": float(h.avg_price), "last": last, "pnl": (last - h.avg_price) * q,
                         "pct": pct, "day_chg": day_chg, "run_chg": run_chg, "run_low": run_low,
                         "stop_pct": sp, "stop_px": stop, "tp_pct": tp, "run_pct": kp,
                         "below": below, "up": up,
                         "asked": a_stop.get("state") == "asked" and time.time() - float(a_stop.get("at", 0)) < ASK_TTL_S,
                         "held_today": a_stop.get("state") == "hold",
                         "up_asked": a_up.get("state") == "asked", "up_held": a_up.get("state") == "hold",
                         "net_if_sold": (last - h.avg_price) * q - self._exit_cost(sym, last, q),
                         "sig": (self.sigs.get(sym) or (0, None))[1],
                         "sig_asked": bool(self._ask(sym, "sig")),
                         "last_buy": next((f["at"] for f in reversed(fl) if f["side"] == "BUY"), None),
                         "last_sell": next((f["at"] for f in reversed(fl) if f["side"] == "SELL"), None)})
        rows.sort(key=lambda r: r["pct"])
        self.rows = rows
        return rows

    def _my_fills(self, sym: str) -> list[dict]:
        """토스에서 직접 사고판 체결 (토스 주문 내역, 오래된 → 최근). 없으면 빈 목록."""
        try:
            return [f for f in self.e.toss_fills(sym) if f.get("mine")]
        except Exception:  # noqa: BLE001
            return []

    def _exit_cost(self, sym: str, px: float, q: int) -> float:
        try:
            return float(self.e.pf.est_exit_cost(px, q, sym))
        except Exception:  # noqa: BLE001
            return 0.0

    def _day(self) -> str:
        return self.e.day.isoformat()

    def view(self) -> dict:
        tot = sum(r["pnl"] for r in self.rows)
        cost = sum(r["avg"] * r["qty"] for r in self.rows)
        return {"rows": self.rows, "stop_pct": self.st.get("stop_pct", DEFAULT_STOP),
                "tp_pct": self.st.get("tp_pct", DEFAULT_TP), "run_pct": self.st.get("run_pct", DEFAULT_SPIKE),
                "pnl": tot, "pct": (tot / cost) if cost else 0.0, "sold": (self.st.get("sold") or [])[-10:],
                "market": self.e.market,
                "hidden": [{"symbol": s, "name": (getattr(self, "names", {}) or {}).get(s) or s}
                           for s in self.st.get("hidden") or []]}

    def hide(self, sym: str, hide: bool = True) -> dict:
        """보유 목록·알림·텔레그램에서 빼기 (토스 잔고는 그대로, 다시 보이게 할 수 있음)."""
        sym = str(sym or "").strip().upper() if not str(sym or "").isdigit() else str(sym)
        if not sym:
            return {"ok": False, "msg": "종목이 없습니다"}
        cur = list(self.st.get("hidden") or [])
        r = next((x for x in self.rows if x["symbol"] == sym), None)
        name = (r or {}).get("name") or (getattr(self, "names", {}) or {}).get(sym) or sym
        if hide:
            if sym not in cur:
                cur.append(sym)
            self.rows = [x for x in self.rows if x["symbol"] != sym]
            self.names = {**getattr(self, "names", {}), sym: name}
        else:
            cur = [s for s in cur if s != sym]
        self.st["hidden"] = cur
        self.save()
        self.e.log("info", f"내 주식 {name}: " + ("목록·알림에서 숨김" if hide else "다시 보이게 함"), "alert")
        return {"ok": True, "msg": f"{name}: " + ("보유 목록·알림·텔레그램에서 뺐습니다 (토스 잔고는 그대로)" if hide
                                                 else "다시 보이게 했습니다 (다음 잔고 조회부터)")}

    # ------------------------------------------------------------------ 묻기 · 팔기
    def _session(self) -> bool:
        return bool(self.e._is_market_hours())

    async def _load_prev(self, limit: int = 5) -> None:
        """전일 종가 (하루 급등 계산용): 종목마다 하루 한 번, 한 번에 몇 개씩만."""
        md = getattr(self.e, "md", None)
        if md is None or not hasattr(md, "get_daily_candles"):
            return
        day = self._day()
        n = 0
        for r in self.rows:
            pv = self.prev.get(r["symbol"])
            if (pv and pv[0] == day) or n >= limit:
                continue
            n += 1
            try:
                ds = await md.get_daily_candles(r["symbol"], 3)
                past = [d for d in ds if d["t"].date().isoformat() < day and d.get("c")]
                self.prev[r["symbol"]] = (day, float(past[-1]["c"]) if past else 0.0)
                if past:
                    r["day_chg"] = r["last"] / float(past[-1]["c"]) - 1
            except Exception:  # noqa: BLE001
                self.prev[r["symbol"]] = (day, 0.0)          # 오늘은 다시 묻지 않음

    async def _load_runs(self) -> None:
        """지금 급등: 1분마다 최근 30분 1분봉 저점 대비 상승률 (수익 중인 종목만 조회)."""
        md = getattr(self.e, "md", None)
        if md is None or not hasattr(md, "get_candles_1m"):
            return
        for r in self.rows:
            if r["below"] or r["pct"] <= 0 or not r["run_pct"]:
                continue
            try:
                bars = (await md.get_candles_1m(r["symbol"], RUN_MIN + 1))[-RUN_MIN:]
            except Exception:  # noqa: BLE001
                continue
            lows = [float(b.get("l") or b.get("c") or 0) for b in bars if (b.get("l") or b.get("c"))]
            if not lows:
                continue
            low = min(min(lows), r["last"])
            self.runs[r["symbol"]] = (time.time(), low, r["last"] / low - 1)
            r["run_chg"], r["run_low"] = r["last"] / low - 1, low
            r["up"] = self._up_kind(r["pct"], r["run_chg"], r["tp_pct"], r["run_pct"])

    async def check(self) -> None:
        """손절선 아래 / 익절선 위 / 하루 급등 종목이 있으면 묻는다 (종류별로 하루 한 번)."""
        if not self._session():
            return
        await self._load_prev()
        await self._load_runs()
        await self._load_sigs()
        late = self._near_close()
        for r in self.rows:
            sym = r["symbol"]
            if sym in self.busy:
                continue
            if r["below"]:
                if not self._ask(sym, "stop"):
                    await self._ask_stop(r)
            elif late and (r.get("sig") or {}).get("verdict") == "손절 신호" and not self._ask(sym, "sig"):
                await self._ask_sig(r)
            elif r.get("up") and not self._ask(sym, r["up"]):
                await self._ask_up(r, r["up"])

    def _near_close(self) -> bool:
        """차트 손절 신호는 종가 기준이라 장 마감 1시간 전부터만 묻는다 (장중에 켜졌다 꺼지는 것 줄이기)."""
        try:
            from datetime import datetime
            now = datetime.now(self.e.tz)
            hm = now.hour * 60 + now.minute
            return hm >= (14 * 60 + 30 if self.e.market == "KR" else 15 * 60)
        except Exception:  # noqa: BLE001
            return False

    async def _load_sigs(self, every_s: float = 1800) -> None:
        """보유 종목마다 30분에 한 번: 일봉으로 차트 손절 신호 판단 (일봉은 하루 한 번 받고 오늘 값만 지금 가격으로)."""
        md = getattr(self.e, "md", None)
        if md is None or not hasattr(md, "get_daily_candles"):
            return
        from execution.price_study import stop_eval
        glob = (getattr(self.e, "price_study", None) or {}).get("stop")
        day = self._day()
        for r in self.rows:
            sym = r["symbol"]
            hit = self.sigs.get(sym)
            if hit and time.time() - hit[0] < every_s:
                continue
            try:
                dd = self.daily.get(sym)
                if not dd or dd[0] != day:
                    dd = self.daily[sym] = (day, await md.get_daily_candles(sym, 200))
                rows = [dict(x) for x in dd[1]]
                if rows:
                    rows[-1]["c"] = r["last"]
                ev = stop_eval(rows, glob, r["avg"], r["stop_pct"])
                self.sigs[sym] = (time.time(), {"verdict": ev["verdict"], "why": ev["why"],
                                                "on": [x["label"] for x in ev.get("on", [])]})
                r["sig"] = self.sigs[sym][1]
            except Exception:  # noqa: BLE001
                self.sigs[sym] = (time.time(), None)

    async def _ask_sig(self, r: dict) -> None:
        from core.market import fmt_money, fmt_px
        self._set_ask(r["symbol"], "sig", "asked", px=r["last"])
        r["sig_asked"] = True
        m = self.e.market
        sg = r.get("sig") or {}
        text = (f"📉 내 주식 차트 손절 신호: {r['name']}\n{sg.get('why', '')}\n"
                f"{r['qty']}주 · 평균 {fmt_px(r['symbol'], r['avg'])} → 지금 {fmt_px(r['symbol'], r['last'])} "
                f"({r['pct'] * 100:+.1f}%, {fmt_money(m, r['pnl'], signed=True)})\n\n"
                f"과거 일봉 검증에서 이 신호 뒤 더 버티면 평소보다 나빴던 신호입니다. 손절을 누르고 한 번 더 확인하면 "
                f"시장가로 {r['qty']}주를 모두 팝니다 (절반 매도는 절반만). 판단은 직접 하시고, 프로그램 화면에서 근거를 볼 수 있습니다.")
        self.e.log("warn", f"내 주식 {r['name']} 차트 손절 신호 ({sg.get('why', '')}) · 확인을 기다립니다", "alert")
        await self._send(r, text, "손절", "오늘은 보류", "sig")

    async def _send(self, r: dict, text: str, accept_label: str, decline_label: str, kind: str) -> None:
        if self.propose is None:
            return
        sym, m = r["symbol"], self.e.market

        async def accept(sym=sym) -> str:
            return (await self.sell(sym))["msg"]

        async def decline(sym=sym, kind=kind) -> str:
            return self.hold(sym, kind)["msg"]

        async def half(sym=sym) -> str:
            return (await self.sell(sym, 0.5))["msg"]
        prefix = {"stop": "my", "sig": "ms"}.get(kind, "mu")
        n2 = int(r["qty"]) // 2
        try:
            await self.propose(text, accept, decline, decline_label, f"{prefix}{m}{sym}{self._day()}", accept_label,
                               *((half, f"절반 매도 ({n2}주)") if n2 >= 1 else ()))
        except Exception:  # noqa: BLE001
            first_warn(log, "텔레그램 확인 요청 실패")

    async def _ask_stop(self, r: dict) -> None:
        from core.market import fmt_money, fmt_px
        self._set_ask(r["symbol"], "stop", "asked", px=r["last"])
        r["asked"] = True
        m = self.e.market
        text = (f"🛑 내 주식 손절선 도달: {r['name']}\n"
                f"{r['qty']}주 · 평균 {fmt_px(r['symbol'], r['avg'])} → 지금 {fmt_px(r['symbol'], r['last'])} "
                f"({r['pct'] * 100:+.1f}%, {fmt_money(m, r['pnl'], signed=True)})\n"
                f"손절선 {r['stop_pct'] * 100:.0f}% ({fmt_px(r['symbol'], r['stop_px'])})\n\n"
                f"손절을 누르고 한 번 더 확인하면 시장가로 {r['qty']}주를 모두 팝니다 (절반 매도는 절반만). 프로그램 화면에서도 할 수 있습니다.")
        self.e.log("warn", f"내 주식 {r['name']} 손절선 도달 ({r['pct'] * 100:+.1f}%) · 손절할지 확인을 기다립니다", "alert")
        await self._send(r, text, "손절", "오늘은 보류", "stop")

    async def _ask_up(self, r: dict, kind: str) -> None:
        from core.market import fmt_money, fmt_px
        self._set_ask(r["symbol"], kind, "asked", px=r["last"])
        r["up_asked"] = True
        m = self.e.market
        why = (f"평균 대비 {r['pct'] * 100:+.1f}% (익절 알림 +{r['tp_pct'] * 100:.0f}%)" if kind == "tp"
               else f"최근 {RUN_MIN}분 저점 {fmt_px(r['symbol'], r['run_low'])}에서 {r['run_chg'] * 100:+.1f}% 급등 "
                    f"(알림 기준 +{r['run_pct'] * 100:.0f}%)")
        day = f" · 오늘 {r['day_chg'] * 100:+.1f}%" if r.get("day_chg") is not None else ""
        text = (f"📈 내 주식 {'익절선 도달' if kind == 'tp' else '급등'}: {r['name']}\n{why}\n"
                f"{r['qty']}주 · 평균 {fmt_px(r['symbol'], r['avg'])} → 지금 {fmt_px(r['symbol'], r['last'])}{day}\n"
                f"평가 {fmt_money(m, r['pnl'], signed=True)} ({r['pct'] * 100:+.1f}%) · 지금 다 팔면 수수료·세금 빼고 약 "
                f"{fmt_money(m, r['net_if_sold'], signed=True)}\n\n"
                f"'전부 매도'를 누르고 한 번 더 확인하면 시장가로 {r['qty']}주를 모두 팝니다. "
                f"'절반 매도'는 절반만 팝니다.")
        self.e.log("info", f"내 주식 {r['name']} {'익절선 도달' if kind == 'tp' else '급등'} ({why}) · 팔지 확인을 기다립니다", "alert")
        await self._send(r, text, "전부 매도", "계속 보유", kind)

    def hold(self, sym: str, kind: str = "stop") -> dict:
        r = next((x for x in self.rows if x["symbol"] == sym), None)
        if kind == "up":
            kind = (r or {}).get("up") or "tp"
        self._set_ask(sym, kind, "hold")
        name = (r or {}).get("name", sym)
        what = "손절하지 않고 보류" if kind in ("stop", "sig") else "팔지 않고 계속 보유"
        self.e.log("info", f"내 주식 {name}: 오늘은 {what}", "alert")
        return {"ok": True, "msg": f"{name} 오늘은 {what}합니다 (내일 다시 확인)"}

    async def sell(self, sym: str, frac: float = 1.0, qty: int | None = None) -> dict:
        """사용자가 확인한 매도: 사용자 몫 전부(frac=1) 또는 일부(frac, 또는 주 수 qty)를 시장가로."""
        r = next((x for x in self.rows if x["symbol"] == sym), None)
        if r is None:
            return {"ok": False, "msg": "지금 보유 목록에 없는 종목입니다"}
        if not self._session():
            return {"ok": False, "msg": "정규장 시간에만 팔 수 있습니다. 장이 열리면 다시 눌러 주세요"}
        if sym in self.busy:
            return {"ok": False, "msg": "이미 주문 중입니다"}
        if qty is not None:
            qty = max(1, min(int(qty), int(r["qty"])))
        else:
            qty = int(r["qty"]) if frac >= 1 else max(1, int(r["qty"] * frac))
        self.busy.add(sym)
        try:
            got, px, cost, why = await self.e.lane_trade(sym, "SELL", qty, r["last"], "my")
        finally:
            self.busy.discard(sym)
        from core.market import fmt_money, fmt_px
        if got <= 0:
            return {"ok": False, "msg": f"{r['name']} 매도 주문이 체결되지 않았습니다: {why}"}
        pnl = (px - r["avg"]) * got - cost
        if got >= int(r["qty"]):                     # 다 팔았으면 오늘 남은 질문도 끝
            for kind in ("stop", "tp", "spike", "sig"):
                if self._ask(sym, kind):
                    self._set_ask(sym, kind, "sold")
        self.st["sold"] = (list(self.st.get("sold") or []) + [{
            "day": self._day(), "symbol": sym, "name": r["name"], "qty": got, "avg": r["avg"], "px": px, "pnl": pnl}])[-50:]
        self.save()
        word = "손절" if px < r["avg"] else "매도"
        msg = (f"{r['name']} {got}주 {word} · {fmt_px(sym, px)} "
               f"({(px / r['avg'] - 1) * 100:+.1f}%, {fmt_money(self.e.market, pnl, signed=True)})")
        self.e.log("info", f"내 주식 {msg}", "fill")
        return {"ok": True, "msg": msg}

    def set_pct(self, key: str, pct: float, sym: str | None = None) -> dict:
        if key not in DEFAULTS:
            return {"ok": False, "msg": "모르는 설정입니다"}
        pct = max(0.0, min(1.0 if key == "tp_pct" else 0.5, float(pct)))
        if sym:
            self.st.setdefault("per", {}).setdefault(sym, {})[key] = pct
        else:
            self.st[key] = pct
        self.save()
        label = {"stop_pct": ("손절선", "-"), "tp_pct": ("익절 알림", "+"), "run_pct": (f"{RUN_MIN}분 급등 알림", "+")}[key]
        return {"ok": True, "msg": (f"{sym} " if sym else "") + (f"{label[0]} {label[1]}{pct * 100:.0f}%" if pct else f"{label[0]} 끔")}

    def set_stop(self, pct: float, sym: str | None = None) -> dict:
        return self.set_pct("stop_pct", pct, sym)

    def text(self) -> str:
        """텔레그램 /my: 수익률 목록."""
        from core.market import fmt_money, fmt_px
        if not self.rows:
            return f"[{self.e.prof.label}] 직접 산 주식이 없습니다"
        v = self.view()
        out = [f"[{self.e.prof.label}] 내 주식 {len(self.rows)}종목 · {fmt_money(self.e.market, v['pnl'], signed=True)} ({v['pct'] * 100:+.1f}%)"]
        for r in self.rows:
            sg = (r.get("sig") or {}).get("verdict")
            flag = (" 🛑손절선 아래" if r["below"] else " 📉차트 손절 신호" if sg == "손절 신호" else " 📈익절선 위" if r.get("up") == "tp"
                    else " 📈급등" if r.get("up") == "spike" else "")
            day = f" (오늘 {r['day_chg'] * 100:+.1f}%)" if r.get("day_chg") is not None else ""
            out.append(f"  {r['name']} {r['qty']}주 {fmt_px(r['symbol'], r['last'])} "
                       f"{r['pct'] * 100:+.1f}% ({fmt_money(self.e.market, r['pnl'], signed=True)}){day}{flag}")
        return "\n".join(out)
