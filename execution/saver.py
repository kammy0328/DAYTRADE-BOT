"""대기 자금 모으기: 매 거래일 정해 둔 금액만큼 지수·금 ETF 를 사서 그대로 둔다 (팔지 않음).

- 기본은 꺼짐. 설정에서 사용자가 켜야 동작한다. 모드(페이퍼/실거래)마다 따로 기억한다.
- 하루 금액이 1주 값보다 적으면 다음 날로 넘겨 모았다가 1주가 될 때 산다.
- 산 주식은 봇의 단타 장부에 넣지 않는다 (baseline 에 더해 '사용자 보유분'으로 취급 → 봇이 팔지 않음).
- 장부(주수·넣은 돈·이월)는 DB kv 에 둔다.
"""
from __future__ import annotations

from datetime import time as dtime

PRESETS = {"069500": "KODEX 200", "360750": "TIGER 미국S&P500", "411060": "ACE KRX금현물"}
MIN_AMOUNT, MAX_AMOUNT = 1_000, 1_000_000
START = dtime(10, 0)          # 개장 직후 흔들림을 피해 10시 이후에 산다
DEFAULT = {"on": False, "symbol": "069500", "name": PRESETS["069500"], "amount": 10_000, "carry": 0.0, "shares": 0,
           "invested": 0.0, "funded_day": "", "done_day": "", "note": "", "px": 0.0, "buys": []}


class Saver:
    def __init__(self, db):
        self.db = db
        st = db.kv_get("saver") or {}
        self.st = {**DEFAULT, **st, "buys": list(st.get("buys") or [])}
        self.busy = False

    def save(self) -> None:
        self.db.kv_set("saver", self.st)

    # ---- 설정 ----
    def configure(self, on=None, symbol=None, amount=None, name=None) -> dict:
        st = self.st
        if amount is not None:
            try:
                a = int(float(amount))
            except (TypeError, ValueError):
                return {"ok": False, "msg": "하루 금액은 숫자로 입력하세요"}
            if not MIN_AMOUNT <= a <= MAX_AMOUNT:
                return {"ok": False, "msg": f"하루 금액은 {MIN_AMOUNT:,}원 ~ {MAX_AMOUNT:,}원 사이로 정하세요"}
            st["amount"] = a
        if symbol is not None:
            sym = str(symbol).strip().upper()
            if not (len(sym) == 6 and sym.isalnum()):
                return {"ok": False, "msg": "종목 코드는 6자리입니다 (예: 069500)"}
            if sym != st["symbol"]:
                if st["shares"] > 0:
                    return {"ok": False, "msg": f"이미 {st['name']} {st['shares']}주를 모았습니다. 종목을 바꾸려면 토스 앱에서 정리한 뒤 '기록 지우기'를 누르세요"}
                st.update(symbol=sym, name=name or PRESETS.get(sym, sym), px=0.0)
        if on is not None:
            st["on"] = bool(on)
            st["note"] = "" if st["on"] else "꺼져 있음"
        self.save()
        return {"ok": True}

    def reset(self) -> dict:
        """모은 기록만 지운다 (실제 주식은 건드리지 않음). 종목을 바꾸거나 직접 판 뒤에 쓴다."""
        keep = {k: self.st[k] for k in ("on", "symbol", "name", "amount")}
        self.st = {**DEFAULT, **keep, "buys": []}
        self.save()
        return {"ok": True}

    # ---- 하루 한 번 ----
    def due(self, day: str, now: dtime) -> bool:
        return bool(self.st["on"]) and self.st["done_day"] != day and now >= START and not self.busy

    def fund(self, day: str) -> None:
        if self.st["funded_day"] != day:
            self.st["funded_day"] = day
            self.st["carry"] = float(self.st["carry"]) + float(self.st["amount"])
            self.save()

    def plan(self, ask: float) -> int:
        return int(self.st["carry"] // (ask * 1.003)) if ask and ask > 0 else 0

    def skip(self, day: str, note: str, done: bool = True) -> None:
        self.st["note"] = note
        if done:
            self.st["done_day"] = day
        self.save()

    def filled(self, day: str, qty: int, px: float, fees: float = 0.0) -> None:
        cost = qty * px + fees
        st = self.st
        st["shares"] = int(st["shares"]) + qty
        st["invested"] = float(st["invested"]) + cost
        st["carry"] = max(0.0, float(st["carry"]) - cost)
        st["px"] = px
        st["done_day"] = day
        st["note"] = f"{day} {qty}주 매수"
        st["buys"] = (st["buys"] + [[day, qty, px]])[-400:]
        self.save()

    # ---- 화면 ----
    def view(self) -> dict:
        st = self.st
        value = st["shares"] * st["px"]
        return {"on": st["on"], "symbol": st["symbol"], "name": st["name"], "amount": st["amount"], "carry": st["carry"],
                "shares": st["shares"], "invested": st["invested"], "value": value, "px": st["px"],
                "gain": value - st["invested"] if st["shares"] else 0.0, "note": st["note"], "done_day": st["done_day"],
                "n": len(st["buys"]), "last": st["buys"][-1] if st["buys"] else None, "buys": st["buys"][-250:],
                "avg": st["invested"] / st["shares"] if st["shares"] else 0.0, "presets": [[c, n] for c, n in PRESETS.items()],
                "min": MIN_AMOUNT, "max": MAX_AMOUNT}
