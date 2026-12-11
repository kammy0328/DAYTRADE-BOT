"""내 주식 지킴이 (12-11 요청): 사용자가 토스에서 직접 산 주식의 수익률을 보여 주고, 손절선 아래로 내려가면
텔레그램과 프로그램에서 '손절할까요?'를 묻는다. 사용자가 확인해야만 판다 (텔레그램은 두 번 눌러야 실행).

- 대상: 계좌 보유 중 사용자 몫(봇이 산 수량 제외) · 장기 모으기·중기 추세·밤사이 보유 종목은 제외 (프로그램이 따로 관리)
- 손절선: 평균단가 대비 기본 -10% (전체·종목별로 바꿀 수 있음, 0 이면 그 종목은 묻지 않음)
- 같은 종목은 하루 한 번만 묻는다. '오늘은 보류'를 누르면 그날은 다시 묻지 않음
- 정규장에서만 주문 (시장가, 사용자 몫 전부). 판 수량은 사용자 주식(기준 보유)에서 빠진다
"""
from __future__ import annotations

import logging
import time

log = logging.getLogger("my_stocks")

DEFAULT_STOP = 0.10
ASK_TTL_S = 3600            # 묻고 한 시간 안에 답이 없으면 다음 날 다시


class MyStocks:
    def __init__(self, eng):
        self.e = eng
        st = eng.db.kv_get("my_stocks", {}) or {}
        self.st = {"stop_pct": DEFAULT_STOP, "per": {}, "ask": {}, "sold": [], **st}
        self.propose = None      # main 이 넣어 줌: async (text, accept, decline, decline_label, key) -> bool
        self.rows: list[dict] = []
        self.busy: set[str] = set()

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

    def stop_pct(self, sym: str) -> float:
        v = (self.st.get("per") or {}).get(sym, {}).get("stop_pct")
        return float(self.st.get("stop_pct", DEFAULT_STOP) if v is None else v)

    def refresh(self, holds) -> list[dict]:
        """잔고 조회 결과로 사용자 몫 목록을 만든다."""
        bot = self.e.pf.positions
        skip = self.managed()
        rows = []
        for h in holds or []:
            if h.symbol in skip:
                continue
            q = int(h.qty) - (bot[h.symbol].qty if h.symbol in bot else 0)
            q = min(q, int(self.e.pf.baseline.get(h.symbol, q)))
            if q <= 0 or not h.avg_price:
                continue
            last = float(self.e.last_price(h.symbol) or h.last_price or h.avg_price)
            sp = self.stop_pct(h.symbol)
            stop = h.avg_price * (1 - sp) if sp > 0 else 0.0
            ask = (self.st.get("ask") or {}).get(h.symbol) or {}
            rows.append({"symbol": h.symbol, "name": h.name or self.e.scanner.name(h.symbol), "qty": q,
                         "avg": float(h.avg_price), "last": last, "pnl": (last - h.avg_price) * q,
                         "pct": last / h.avg_price - 1, "stop_pct": sp, "stop_px": stop,
                         "below": bool(stop and last <= stop),
                         "asked": ask.get("day") == self._day() and ask.get("state") == "asked"
                         and time.time() - float(ask.get("at", 0)) < ASK_TTL_S,
                         "held_today": ask.get("day") == self._day() and ask.get("state") == "hold"})
        rows.sort(key=lambda r: r["pct"])
        self.rows = rows
        return rows

    def _day(self) -> str:
        return self.e.day.isoformat()

    def view(self) -> dict:
        tot = sum(r["pnl"] for r in self.rows)
        cost = sum(r["avg"] * r["qty"] for r in self.rows)
        return {"rows": self.rows, "stop_pct": self.st.get("stop_pct", DEFAULT_STOP), "pnl": tot,
                "pct": (tot / cost) if cost else 0.0, "sold": (self.st.get("sold") or [])[-10:],
                "market": self.e.market}

    # ------------------------------------------------------------------ 묻기 · 팔기
    def _session(self) -> bool:
        return bool(self.e._is_market_hours())

    async def check(self) -> None:
        """손절선 아래 종목이 있으면 묻는다 (하루 한 번)."""
        if not self._session():
            return
        for r in self.rows:
            if not r["below"] or r["asked"] or r["held_today"] or r["symbol"] in self.busy:
                continue
            ask = (self.st.setdefault("ask", {})).get(r["symbol"]) or {}
            if ask.get("day") == self._day() and ask.get("state") in ("asked", "hold", "sold"):
                continue
            self.st["ask"][r["symbol"]] = {"day": self._day(), "state": "asked", "at": time.time(), "px": r["last"]}
            self.save()
            r["asked"] = True
            from core.market import fmt_money, fmt_px
            m = self.e.market
            text = (f"🛑 내 주식 손절선 도달: {r['name']}\n"
                    f"{r['qty']}주 · 평균 {fmt_px(r['symbol'], r['avg'])} → 지금 {fmt_px(r['symbol'], r['last'])} "
                    f"({r['pct'] * 100:+.1f}%, {fmt_money(m, r['pnl'], signed=True)})\n"
                    f"손절선 {r['stop_pct'] * 100:.0f}% ({fmt_px(r['symbol'], r['stop_px'])})\n\n"
                    f"손절을 누르고 한 번 더 확인하면 시장가로 {r['qty']}주를 모두 팝니다. 프로그램 화면에서도 할 수 있습니다.")
            self.e.log("warn", f"내 주식 {r['name']} 손절선 도달 ({r['pct'] * 100:+.1f}%) · 손절할지 확인을 기다립니다", "alert")
            if self.propose is not None:
                sym = r["symbol"]

                async def accept(sym=sym) -> str:
                    return (await self.sell(sym))["msg"]

                async def decline(sym=sym) -> str:
                    return self.hold(sym)["msg"]
                try:
                    await self.propose(text, accept, decline, "오늘은 보류", f"my{m}{sym}{self._day()}")
                except Exception:  # noqa: BLE001
                    log.debug("텔레그램 확인 요청 실패", exc_info=True)

    def hold(self, sym: str) -> dict:
        self.st.setdefault("ask", {})[sym] = {"day": self._day(), "state": "hold", "at": time.time()}
        self.save()
        name = next((r["name"] for r in self.rows if r["symbol"] == sym), sym)
        self.e.log("info", f"내 주식 {name}: 오늘은 손절하지 않고 보류", "alert")
        return {"ok": True, "msg": f"{name} 오늘은 보류합니다 (내일 다시 확인)"}

    async def sell(self, sym: str) -> dict:
        """사용자가 확인한 손절: 사용자 몫 전부 시장가."""
        r = next((x for x in self.rows if x["symbol"] == sym), None)
        if r is None:
            return {"ok": False, "msg": "지금 보유 목록에 없는 종목입니다"}
        if not self._session():
            return {"ok": False, "msg": "정규장 시간에만 팔 수 있습니다. 장이 열리면 다시 눌러 주세요"}
        if sym in self.busy:
            return {"ok": False, "msg": "이미 주문 중입니다"}
        self.busy.add(sym)
        try:
            got, px, cost, why = await self.e.lane_trade(sym, "SELL", int(r["qty"]), r["last"], "my")
        finally:
            self.busy.discard(sym)
        from core.market import fmt_money, fmt_px
        if got <= 0:
            return {"ok": False, "msg": f"{r['name']} 손절 주문이 체결되지 않았습니다: {why}"}
        pnl = (px - r["avg"]) * got - cost
        self.st.setdefault("ask", {})[sym] = {"day": self._day(), "state": "sold", "at": time.time()}
        self.st["sold"] = (list(self.st.get("sold") or []) + [{
            "day": self._day(), "symbol": sym, "name": r["name"], "qty": got, "avg": r["avg"], "px": px, "pnl": pnl}])[-50:]
        self.save()
        msg = (f"{r['name']} {got}주 손절 · {fmt_px(sym, px)} "
               f"({(px / r['avg'] - 1) * 100:+.1f}%, {fmt_money(self.e.market, pnl, signed=True)})")
        self.e.log("info", f"내 주식 {msg}", "fill")
        return {"ok": True, "msg": msg}

    def set_stop(self, pct: float, sym: str | None = None) -> dict:
        pct = max(0.0, min(0.5, float(pct)))
        if sym:
            self.st.setdefault("per", {})[sym] = {"stop_pct": pct}
        else:
            self.st["stop_pct"] = pct
        self.save()
        return {"ok": True, "msg": (f"{sym} " if sym else "") + (f"손절선 -{pct * 100:.0f}%" if pct else "손절 확인 끔")}

    def text(self) -> str:
        """텔레그램 /my: 수익률 목록."""
        from core.market import fmt_money, fmt_px
        if not self.rows:
            return f"[{self.e.prof.label}] 직접 산 주식이 없습니다"
        v = self.view()
        out = [f"[{self.e.prof.label}] 내 주식 {len(self.rows)}종목 · {fmt_money(self.e.market, v['pnl'], signed=True)} ({v['pct'] * 100:+.1f}%)"]
        for r in self.rows:
            flag = " 🛑손절선 아래" if r["below"] else ""
            out.append(f"  {r['name']} {r['qty']}주 {fmt_px(r['symbol'], r['last'])} "
                       f"{r['pct'] * 100:+.1f}% ({fmt_money(self.e.market, r['pnl'], signed=True)}){flag}")
        return "\n".join(out)
