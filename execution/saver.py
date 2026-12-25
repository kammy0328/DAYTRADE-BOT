"""장기 모으기: 매 거래일 정한 금액을 지수·금 ETF 바구니에 비율대로 나눠 사서 그대로 둔다 (팔지 않음).

- 무엇을 얼마나 살지는 프로그램이 계획(execution/hold_plan.py)을 세워 제안하고, 사용자는 수락·거절만 한다.
  직접 정하기도 그대로 된다. 기본은 꺼짐. 모드(페이퍼/실거래)마다 따로 기억한다.
- 종목마다 하루 몫(금액×비율)을 쌓아 두었다가 1주 값이 되면 산다.
- 산 주식은 봇의 단타 장부에 넣지 않는다 (baseline 에 더해 '사용자 보유분'으로 취급 → 봇이 팔지 않음).
- 비율을 바꿔도 이미 모은 주식은 그대로 두고, 앞으로 살 몫만 바뀐다.
"""
from __future__ import annotations

from datetime import time as dtime

PRESETS = {"069500": "KODEX 200", "360750": "TIGER 미국S&P500", "411060": "ACE KRX금현물"}
MIN_AMOUNT, MAX_AMOUNT = 1_000, 1_000_000
ADVANCE_FRAC = 0.10            # 1주 값의 10% 까지 모자라면 미리 당겨 산다 (12-14)
START = dtime(10, 0)          # 개장 직후 흔들림을 피해 10시 이후에 산다
OPEN_WAIT_MIN = 60            # 평소 9시 개장 + 1시간 = 10시


def start_time(open_t: dtime | None = None) -> dtime:
    """오늘 사기 시작하는 시각. 평소엔 10시. 개장이 늦춰진 날(새해 첫 거래일·수능일은 10시 개장)에는 개장 1시간 뒤.
    12-25: 시각이 10시로 고정이라 그런 날에는 개장 5분 뒤(진입 보류가 풀리자마자)에 사게 돼 있었다."""
    if open_t is None:
        return START
    m = min(23 * 60 + 59, open_t.hour * 60 + open_t.minute + OPEN_WAIT_MIN)
    return max(START, dtime(m // 60, m % 60))
DEFAULT = {"on": False, "amount": 10_000, "basket": [], "funded_day": "", "done_day": "", "note": "", "buys": [], "plan_from": "",
           "auto": False, "manual": False}
AUTO_TARGET = 0.10            # 하루 금액 자동: 자산 배분 판단이 없을 때 장기 모으기 목표 = 총자산의 10%
AUTO_DAYS = 60                # 목표까지 모자란 돈을 약 3개월(60거래일)에 나눠 채운다


def auto_amount(total: float, target: float, value: float) -> int:
    """하루 금액 = (총자산 × 목표 비중 − 지금 모은 평가액) ÷ 60거래일, 1,000원 단위. 목표를 넘었으면 최소 금액."""
    need = max(0.0, float(total) * float(target) - float(value))
    a = int(round(need / AUTO_DAYS / 1000.0)) * 1000
    return max(MIN_AMOUNT, min(MAX_AMOUNT, a))


def auto_change(old: int, total: float, target: float, value: float) -> int | None:
    """자동 금액을 바꿀지: 바꿀 금액, 그대로 두면 None.
    총자산이 경계에서 오르내리면 금액이 5분마다 바뀌었다(12-11: 17,000↔18,000) → 반올림 전 값이 지금 금액에서
    15%(적어도 750원) 넘게 벗어날 때만 바꾼다. 12-25: 예전 '2,000원 미만 차이는 무시'는 1,000원 → 2,000원(두 배)도 막았다."""
    raw = max(0.0, float(total) * float(target) - float(value)) / AUTO_DAYS
    amt = auto_amount(total, target, value)
    if old and abs(raw - old) < max(750.0, old * 0.15):
        return None
    return amt if amt != int(old or 0) else None


def plan_text(mp: dict, money) -> str:
    """이번 달 계획 한 줄 (앱·텔레그램 공통). money: 금액 → 글자."""
    nx = mp.get("next")
    when = ""
    if nx and nx.get("date"):
        y, m, d = nx["date"].split("-")
        when = f" ({int(m)}/{int(d)}쯤)"
    if (mp.get("need") or 0) > 0:
        rows = mp.get("buys") or []
        what = " · ".join(b["what"] for b in rows[:3]) + (f" 등 {len(rows)}번" if len(rows) > 3 else "")
        tail = f" → {money(mp['deposit'])} 더 넣으면 됩니다" if (mp.get("deposit") or 0) > 0 else " → 지금 돈으로 충분합니다"
        return (f"이번 달 남은 거래일 약 {mp['days']}일 동안 살 것: {what} (약 {money(mp['need'])}) · "
                f"주문가능 {money(mp['available'])}{tail}")
    if nx:
        return (f"이번 달에는 살 차례가 없습니다 (하루 {money(mp.get('amount') or 0)}씩 모으는 중). "
                f"다음 매수는 약 {nx['in']}거래일 뒤{when} {nx['what']}, 그때 약 {money(nx['cost'])} 필요")
    return f"하루 {money(mp.get('amount') or 0)}씩으로는 약 1년 안에 살 차례가 오지 않습니다"


def _item(symbol: str, name: str, weight: float) -> dict:
    return {"symbol": symbol, "name": name, "weight": float(weight), "carry": 0.0, "shares": 0, "invested": 0.0, "px": 0.0}


class Saver:
    def __init__(self, db):
        self.db = db
        st = db.kv_get("saver") or {}
        self.st = {**DEFAULT, **st, "buys": list(st.get("buys") or []), "basket": list(st.get("basket") or [])}
        if not self.st["basket"]:                     # 예전 한 종목 기록 → 바구니 한 칸으로 옮김
            sym = st.get("symbol") or "069500"
            it = _item(sym, st.get("name") or PRESETS.get(sym, sym), 1.0)
            it.update(carry=float(st.get("carry") or 0.0), shares=int(st.get("shares") or 0),
                      invested=float(st.get("invested") or 0.0), px=float(st.get("px") or 0.0))
            self.st["basket"] = [it]
            self.st["buys"] = [b if len(b) >= 4 else [*b, sym] for b in self.st["buys"]]
        for k in ("symbol", "name", "carry", "shares", "invested", "px"):
            self.st.pop(k, None)
        if int(self.st.get("rule_v") or 1) < 2:
            # 12-14 '하루 금액만큼 미리 당겨 사기'로 바뀜: 오늘 모자라서 못 산 날이면 오늘 한 번 더 확인 (적립은 다시 안 함)
            self.st["rule_v"] = 2
            d = self.st.get("done_day") or ""
            if d and d == self.st.get("funded_day") and not any(b[0] == d for b in self.st["buys"]) \
                    and "모으는 중" in (self.st.get("note") or ""):
                self.st["done_day"] = ""
        self.busy = False

    def save(self) -> None:
        if self.__dict__.get("_sim"):                 # 앞날을 미리 돌려 보는 중에는 저장하지 않는다
            return
        self.db.kv_set("saver", self.st)

    def item(self, sym: str) -> dict | None:
        return next((i for i in self.st["basket"] if i["symbol"] == sym), None)

    def active(self) -> list[dict]:
        return [i for i in self.st["basket"] if i["weight"] > 0]

    # ---- 설정 ----
    def set_basket(self, weights: list[tuple[str, str, float]]) -> None:
        """비율만 바꾼다. 빠진 종목은 비율 0 으로 남겨 모은 주식을 계속 보여 준다."""
        tot = sum(max(0.0, w) for _, _, w in weights) or 1.0
        new = {s: (n, max(0.0, w) / tot) for s, n, w in weights}
        for it in self.st["basket"]:
            if it["symbol"] in new:
                it["name"], it["weight"] = new[it["symbol"]][0] or it["name"], new.pop(it["symbol"])[1]
            else:
                it["weight"] = 0.0
        for s, (n, w) in new.items():
            self.st["basket"].append(_item(s, n or PRESETS.get(s, s), w))
        self.st["basket"] = [i for i in self.st["basket"] if i["weight"] > 0 or i["shares"] > 0 or i["carry"] > 0]

    def configure(self, on=None, symbol=None, amount=None, name=None, basket=None, auto=None, manual=None) -> dict:
        """manual=True 와 amount: 하루 금액을 사용자가 직접 정한다 (12-25: 자동 금액이 하루 1,000원이라 몇 달 동안 살 차례가 없었다).
        이 표시가 있으면 프로그램이 금액을 자동으로 되돌리지 않는다. 종목은 그대로 지수·금 세 종목. auto=True 로 풀린다."""
        st = self.st
        if manual and amount is None:
            return {"ok": False, "msg": "하루 금액을 입력하세요"}
        if auto is not None:
            st["auto"] = bool(auto)
            if auto:
                st["manual"] = False
        if amount is not None and auto is None:
            try:
                if int(float(amount)) != int(st["amount"]):
                    st["auto"] = False            # 금액을 직접 바꾸면 자동은 끔
            except (TypeError, ValueError):
                pass
        if amount is not None:
            try:
                a = int(float(amount))
            except (TypeError, ValueError):
                return {"ok": False, "msg": "하루 금액은 숫자로 입력하세요"}
            if not MIN_AMOUNT <= a <= MAX_AMOUNT:
                return {"ok": False, "msg": f"하루 금액은 {MIN_AMOUNT:,}원 ~ {MAX_AMOUNT:,}원 사이로 정하세요"}
            st["amount"] = a
            if manual:
                st["manual"], st["auto"] = True, False
        if basket is not None:
            rows = []
            for b in basket:
                sym = str(b.get("symbol", "")).strip().upper()
                if not (len(sym) == 6 and sym.isalnum()):
                    return {"ok": False, "msg": f"종목 코드가 잘못됐습니다: {sym or '빈 값'}"}
                rows.append((sym, b.get("name") or PRESETS.get(sym, sym), float(b.get("weight", 0))))
            if not rows or sum(w for _, _, w in rows) <= 0:
                return {"ok": False, "msg": "비율이 0 입니다"}
            self.set_basket(rows)
        elif symbol is not None:
            sym = str(symbol).strip().upper()
            if not (len(sym) == 6 and sym.isalnum()):
                return {"ok": False, "msg": "종목 코드는 6자리입니다 (예: 069500)"}
            self.set_basket([(sym, name or PRESETS.get(sym, sym), 1.0)])
        if st.get("auto") and basket is None and symbol is None:
            self.ensure_auto_basket()
        if on is not None:
            st["on"] = bool(on)
            st["note"] = "" if st["on"] else "꺼져 있음"
        self.save()
        return {"ok": True}

    def ensure_auto_basket(self) -> bool:
        """자동일 때 종목은 지수·금 세 종목 똑같이 (12-09 연구: 3년 넘게 손실 없음·최대 하락 가장 작음). 바꿨으면 True.
        이미 모은 종목의 기록(모은 돈·매수)은 set_basket 이 그대로 둔다."""
        act = {i["symbol"] for i in self.st["basket"] if i["weight"] > 0}
        if act == set(PRESETS) and len({round(i["weight"], 6) for i in self.st["basket"] if i["weight"] > 0}) == 1:
            return False
        self.set_basket([(c, n, 1.0) for c, n in PRESETS.items()])
        return True

    def reset(self) -> dict:
        """모은 기록만 지운다 (실제 주식은 건드리지 않음). 직접 판 뒤에 쓴다."""
        keep = {k: self.st[k] for k in ("on", "amount")}
        basket = [_item(i["symbol"], i["name"], i["weight"]) for i in self.st["basket"] if i["weight"] > 0]
        self.st = {**DEFAULT, **keep, "basket": basket, "buys": []}
        self.save()
        return {"ok": True}

    # ---- 하루 한 번 ----
    def due(self, day: str, now: dtime, start: dtime = START) -> bool:
        return bool(self.st["on"]) and self.st["done_day"] != day and now >= start and not self.busy and bool(self.active())

    def fund(self, day: str) -> None:
        if self.st["funded_day"] != day:
            self.st["funded_day"] = day
            for it in self.active():
                it["carry"] = float(it["carry"]) + float(self.st["amount"]) * it["weight"]
            self.save()

    def preview(self, day: str, asks: dict[str, float]) -> dict[str, int]:
        """오늘 차례에 살 것 미리 보기 (아직 적립 안 했으면 적립한 셈 치고). 상태는 바꾸지 않는다."""
        import copy
        saved = self.st
        self.st = copy.deepcopy(saved)
        try:
            if self.st["funded_day"] != day:
                for it in self.active():
                    it["carry"] = float(it["carry"]) + float(self.st["amount"]) * it["weight"]
            return self.pooled_plan(asks)
        finally:
            self.st = saved

    def simulate(self, asks: dict[str, float], turns: int, today_pending: bool, day: str = "") -> list[dict]:
        """지금 가격·하루 금액이 그대로라고 보고 앞으로 turns 번의 차례에 무엇을 사게 되는지. 상태는 바꾸지 않는다.
        today_pending: 오늘 차례가 아직 남았으면 True (첫 차례 = 오늘). day(오늘 날짜)에 오늘 몫을 이미 넣었으면 다시 넣지 않는다.
        반환: [{"turn": 몇 번째 차례(0부터), "buys": {종목: 주}, "cost": 드는 돈}] (사는 차례만)"""
        import copy
        asks = {k: float(v) for k, v in asks.items() if v}
        if not self.st.get("on") or not asks or turns <= 0:
            return []
        saved = self.st
        self.st = copy.deepcopy(saved)
        self.__dict__["_sim"] = True
        out: list[dict] = []
        try:
            funded_today = bool(today_pending and day and self.st.get("funded_day") == day)
            for t in range(int(turns)):
                if not (t == 0 and funded_today):
                    for it in self.active():
                        it["carry"] = float(it["carry"]) + float(self.st["amount"]) * it["weight"]
                want = {k: q for k, q in self.pooled_plan(asks).items() if q > 0}
                if not want:
                    continue
                cost = 0.0
                for k, q in want.items():
                    self.filled("sim", k, q, asks[k], q * asks[k] * 0.00015)
                    cost += q * asks[k]
                out.append({"turn": t, "buys": want, "cost": cost})
            return out
        finally:
            self.st = saved
            self.__dict__.pop("_sim", None)

    def forecast(self, asks: dict[str, float], today_pending: bool, day: str = "", max_turns: int = 260) -> dict | None:
        """다음에 사게 되는 차례 (없으면 None = 약 1년 안에 살 차례가 오지 않음)."""
        for n in sorted({min(5, max_turns), min(40, max_turns), max_turns}):      # 첫 매수가 나올 때까지만 넓혀 간다
            got = self.simulate(asks, n, today_pending, day)
            if got:
                return got[0]
        return None

    def plan(self, sym: str, ask: float) -> int:
        it = self.item(sym)
        return int(it["carry"] // (ask * 1.003)) if it and ask and ask > 0 else 0

    def pooled_plan(self, asks: dict[str, float]) -> dict[str, int]:
        """모은 돈을 한 통으로 보고, 목표 비율보다 '몇 주어치' 가장 모자란 종목부터 1주씩 산다.
        12-09: 하루 9,000원을 셋으로 나눠 종목마다 1주 값이 찰 때까지 기다리니 KODEX 200(8만원대)은 28일, 나머지도 8일 동안
        아무것도 안 샀다 → 통으로 모으면 3일째부터 사고, 비율은 몇 주 안에 1/3씩으로 맞춰진다 (가장 모자란 종목을 못 사면 기다림)."""
        act = [i for i in self.active() if asks.get(i["symbol"])]
        pool = sum(float(i["carry"]) for i in self.active())       # 미리 당겨 쓴 몫(음수)도 빼고 본다
        # 12-14: 모은 돈 23,027원이 1주 23,280원에 253원 모자라 하루를 그냥 넘겼다 → 조금 모자라면 미리 당겨 산다
        # (모자란 돈이 1주 값의 10% 이하이면서 하루 금액 이하일 때만, 다음 적립에서 갚음, 이미 당겨 쓴 상태면 기다림)
        day_amt = float(self.st.get("amount") or 0.0)
        inv = {i["symbol"]: float(i["invested"]) for i in act}
        out: dict[str, int] = {}
        for _ in range(50):
            if not act:
                break
            tot = sum(inv.values()) + pool
            px = {i["symbol"]: asks[i["symbol"]] * 1.003 for i in act}
            gap = {i["symbol"]: i["weight"] * tot - inv[i["symbol"]] for i in act}
            k = max(gap, key=lambda s: gap[s] / px[s])
            adv = min(day_amt, px[k] * ADVANCE_FRAC)
            if gap[k] < px[k] * 0.5 or pool < 0 or pool + adv < px[k]:
                break
            out[k] = out.get(k, 0) + 1
            inv[k] += px[k]
            pool -= px[k]
        return out

    def skip(self, day: str, note: str, done: bool = True) -> None:
        self.st["note"] = note
        if done:
            self.st["done_day"] = day
        self.save()

    def filled(self, day: str, sym: str, qty: int, px: float, fees: float = 0.0) -> None:
        it = self.item(sym)
        if it is None:
            return
        cost = qty * px + fees
        it["shares"] = int(it["shares"]) + qty
        it["invested"] = float(it["invested"]) + cost
        rest = cost - max(0.0, float(it["carry"]))
        it["carry"] = max(0.0, float(it["carry"]) - cost)
        for o in sorted(self.active(), key=lambda i: -float(i["carry"])):    # 모자란 만큼은 다른 종목 몫에서 (통으로 모으기)
            if rest <= 0:
                break
            if o is it:
                continue
            take = min(rest, max(0.0, float(o["carry"])))
            o["carry"] = float(o["carry"]) - take
            rest -= take
        if rest > 0:                                  # 하루 금액만큼 미리 당겨 산 몫: 다음 적립에서 갚는다
            it["carry"] = float(it["carry"]) - rest
        it["px"] = px
        self.st["buys"] = (self.st["buys"] + [[day, qty, px, sym]])[-600:]
        self.save()

    # ---- 화면 ----
    def series(self) -> list[list]:
        """날짜별 [날짜, 넣은 돈 누계, 그날까지 산 주식의 평가액(종목별 마지막 체결가)]. 마지막 점은 지금 가격."""
        held: dict[str, int] = {}
        last: dict[str, float] = {}
        inv = 0.0
        out: dict[str, list] = {}
        for b in self.st["buys"]:
            day, q, px = b[0], b[1], b[2]
            sym = b[3] if len(b) > 3 else (self.st["basket"][0]["symbol"] if self.st["basket"] else "")
            held[sym] = held.get(sym, 0) + q
            last[sym] = px
            inv += q * px
            out[day] = [day, inv, sum(held[s] * last[s] for s in held)]
        return list(out.values())

    def view(self) -> dict:
        st = self.st
        items = []
        for it in st["basket"]:
            v = it["shares"] * it["px"]
            items.append({**it, "value": v, "gain": v - it["invested"] if it["shares"] else 0.0,
                          "avg": it["invested"] / it["shares"] if it["shares"] else 0.0})
        act = [i for i in items if i["weight"] > 0]
        shares = sum(i["shares"] for i in items)
        invested = sum(i["invested"] for i in items)
        value = sum(i["value"] for i in items)
        name = act[0]["name"] if len(act) == 1 else (f"{len(act)}종목 나눠" if act else "종목 없음")
        first = act[0] if act else (items[0] if items else _item("069500", PRESETS["069500"], 1.0))
        return {"on": st["on"], "amount": st["amount"], "basket": items, "name": name,
                "symbol": first["symbol"], "carry": sum(i["carry"] for i in items), "shares": shares, "invested": invested,
                "value": value, "gain": value - invested if shares else 0.0, "px": first["px"],
                "avg": invested / shares if shares else 0.0, "note": st["note"], "done_day": st["done_day"],
                "n": len(st["buys"]), "last": st["buys"][-1] if st["buys"] else None, "buys": st["buys"][-250:],
                "series": self.series(), "presets": [[c, n] for c, n in PRESETS.items()], "min": MIN_AMOUNT, "max": MAX_AMOUNT,
                "plan_from": st.get("plan_from", ""), "auto": bool(st.get("auto")), "manual": bool(st.get("manual")),
                "cash": st.get("cash") or None,
                "month": st.get("month") if "text" in (st.get("month") or {}) else None}      # 예전 형식(12-23)은 다시 계산될 때까지 숨김
