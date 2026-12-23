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
DEFAULT = {"on": False, "amount": 10_000, "basket": [], "funded_day": "", "done_day": "", "note": "", "buys": [], "plan_from": "",
           "auto": False}
AUTO_TARGET = 0.10            # 하루 금액 자동: 자산 배분 판단이 없을 때 장기 모으기 목표 = 총자산의 10%
AUTO_DAYS = 60                # 목표까지 모자란 돈을 약 3개월(60거래일)에 나눠 채운다


def auto_amount(total: float, target: float, value: float) -> int:
    """하루 금액 = (총자산 × 목표 비중 − 지금 모은 평가액) ÷ 60거래일, 1,000원 단위. 목표를 넘었으면 최소 금액."""
    need = max(0.0, float(total) * float(target) - float(value))
    a = int(round(need / AUTO_DAYS / 1000.0)) * 1000
    return max(MIN_AMOUNT, min(MAX_AMOUNT, a))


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

    def configure(self, on=None, symbol=None, amount=None, name=None, basket=None, auto=None) -> dict:
        st = self.st
        if auto is not None:
            st["auto"] = bool(auto)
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
    def due(self, day: str, now: dtime) -> bool:
        return bool(self.st["on"]) and self.st["done_day"] != day and now >= START and not self.busy and bool(self.active())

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
                "plan_from": st.get("plan_from", ""), "auto": bool(st.get("auto")),
                "cash": st.get("cash") or None, "month": st.get("month") or None}
