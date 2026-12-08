"""자금 배분 제안: 국내·미국 단타, 코인, 장기 모으기 사이에서 돈을 어떻게 옮길지 규칙으로 점검한다 (5분마다).

제안만 한다. 돈을 옮기거나 환전하지 않는다 (환전·입금은 사용자가 토스 앱에서).
앱 안에서 바로 할 수 있는 것(장기 모으기 하루 금액 바꾸기)만 '적용' 버튼을 단다.

규칙
1. 미국 자금 부족: 미국 운용 금액으로 살 수 있는 후보가 절반 미만이고 국내 주문가능에 여유가 있으면 환전 제안
2. 국내 쉬는 돈: 실거래 국내 주문가능이 운용 금액보다 훨씬 크면 장기 모으기(꺼져 있을 때) 안내
3. 수익 덜어 두기: 실거래 국내 단타 누적 수익이 운용 금액의 5%(최소 5만원)를 넘으면, 그 절반을 20거래일 동안
   장기 모으기에 나눠 넣도록 하루 금액을 올리는 제안 (단타 손실 위험에서 떼어 놓기)
4. 성적 부진: 실거래 성적 감속이 걸리면 운용 금액을 늘리지 말라는 경고
5. 코인: 페이퍼 결과만 알린다 (실거래 미연결이라 옮길 대상이 아님)
"""
from __future__ import annotations

import json
import time
from pathlib import Path

SWEEP_SHARE = 0.5
SWEEP_DAYS = 20
SWEEP_MIN_KRW = 50_000
SWEEP_MIN_PCT = 0.05


def _man(v: float) -> str:
    v = round(v / 10_000)
    return f"{v:,}만원"


class Allocator:
    def __init__(self, data_dir: Path):
        self.path = Path(data_dir) / "alloc_state.json"
        try:
            self.state = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            self.state = {}
        self.state.setdefault("dismissed", {})
        self.state.setdefault("swept", {})
        self.state.setdefault("notified", {})
        self.items: list[dict] = []
        self.at = 0.0

    def _save(self) -> None:
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.state, ensure_ascii=False), encoding="utf-8")
        tmp.replace(self.path)

    def dismiss(self, key: str, days: float = 3) -> dict:
        self.state["dismissed"][key] = time.time() + days * 86400
        self._save()
        self.items = [i for i in self.items if i["key"] != key]
        return {"ok": True}

    def mark_swept(self, market: str, cum: float) -> None:
        self.state["swept"][market] = cum
        self._save()

    # ------------------------------------------------------------------ 점검
    def check(self, engines: dict, coin=None, futs=()) -> list[dict]:
        out: list[dict] = []
        kr, us = engines.get("KR"), engines.get("US")
        kr_bp = (kr.account.get("buying_power") or 0.0) if kr is not None else 0.0
        kr_live = kr is not None and kr.mode == "live"
        fx = (us.fx_krw if us is not None else None) or 0.0

        # 1. 미국 자금 부족 → 국내 돈 환전 제안
        if us is not None:
            f = us.fund_view()
            if f and f["short"]:
                lvl = f["levels"][0] if f["levels"] else None
                us_bp = us.account.get("buying_power") or 0.0
                detail = f"지금 운용 금액 ${f['capital']:,.0f} 로는 오늘 후보 {f['n']}종목 중 {f['ok']}종목만 1주라도 살 수 있습니다."
                if lvl:
                    detail += f" ${lvl['capital']:,.0f} 이면 {lvl['ok']}종목."
                need_usd = max(0.0, lvl["capital"] - us_bp) if lvl else 0.0
                if lvl and fx and kr_bp >= need_usd * fx * 1.2:
                    krw = need_usd * fx
                    out.append({"key": "us_short", "level": "move", "from": "국내 주문가능", "to": "미국 단타",
                                "title": f"국내 → 미국 약 {_man(krw)} 환전",
                                "detail": detail + f" 국내 주문가능 {_man(kr_bp)} 중 약 {_man(krw)}(${need_usd:,.0f})을 토스 앱에서 달러로 "
                                                   f"환전한 뒤, 미국 탭 운용 금액을 ${lvl['capital']:,.0f} 로 올리세요.",
                                "action": {"kind": "open", "market": "US", "label": "미국 탭 열기"}})
                else:
                    out.append({"key": "us_short", "level": "move", "from": "입금", "to": "미국 단타",
                                "title": "미국 운용 금액이 작습니다",
                                "detail": detail + " 토스 앱에서 달러를 채운 뒤 미국 탭 운용 금액을 올리세요.",
                                "action": {"kind": "open", "market": "US", "label": "미국 탭 열기"}})

        # 3. 국내 단타 수익 덜어 두기 → 장기 모으기
        sv = getattr(kr, "saver", None) if kr is not None else None
        if kr_live and sv is not None:
            cum = kr.db.cumulative()
            base = float(self.state["swept"].get("KR", 0.0))
            gain = float(cum.get("net") or 0.0) - base
            cap = kr.risk.capital
            if cum.get("trades", 0) >= 5 and gain >= max(SWEEP_MIN_KRW, cap * SWEEP_MIN_PCT):
                part = gain * SWEEP_SHARE
                add = max(1000, int(part / SWEEP_DAYS // 1000 * 1000))
                v = sv.view()
                new_amt = min(v["max"], (v["amount"] if v["on"] else 0) + add)
                out.append({"key": "kr_sweep", "level": "move", "from": "국내 단타 수익", "to": "장기 모으기",
                            "title": f"국내 단타 수익 {_man(gain)} 중 절반을 장기로",
                            "detail": f"실거래 국내 단타 누적 수익이 {gain:,.0f}원입니다. 절반({part:,.0f}원)을 {SWEEP_DAYS}거래일 동안 "
                                      f"{v['name']} 에 나눠 넣으면 단타 손실 위험에서 떼어 둘 수 있습니다. 장기 모으기 하루 금액 "
                                      f"{(v['amount'] if v['on'] else 0):,}원 → {new_amt:,}원.",
                            "action": {"kind": "cmd", "market": "KR", "cmd": "save_config", "arg": {"on": True, "amount": new_amt},
                                       "label": "하루 금액 올리기", "sweep": float(cum.get("net") or 0.0)}})

        # 2. 국내 쉬는 돈 → 장기 모으기 안내 (꺼져 있을 때만)
        if kr_live and sv is not None and not sv.st["on"]:
            cap = kr.risk.capital
            idle = kr_bp - cap
            if kr_bp > cap * 3 and idle >= 1_000_000:
                out.append({"key": "kr_idle", "level": "info", "from": "국내 주문가능", "to": "장기 모으기",
                            "title": f"국내 쉬는 돈 {_man(idle)}",
                            "detail": f"주문가능 {_man(kr_bp)} 중 단타 운용 금액은 {_man(cap)}입니다. 쓰지 않는 돈을 매 거래일 "
                                      f"조금씩 지수·금 ETF 로 모으는 장기 모으기를 켤 수 있습니다 (기본 꺼짐).",
                            "action": {"kind": "open", "view": "hold", "label": "장기 탭 열기"}})

        # 4. 성적 부진 경고
        for m, e in engines.items():
            r = e.risk.to_dict()
            if e.mode == "live" and r.get("slow_reason"):
                out.append({"key": f"slow_{m}", "level": "warn", "from": "", "to": "",
                            "title": f"{e.prof.label} 단타 성적 부진",
                            "detail": f"{r['slow_reason']}. 회복될 때까지 이 시장 운용 금액은 늘리지 않는 편이 안전합니다.",
                            "action": None})

        # 5. 코인 페이퍼 (정보만)
        trades = net = 0.0
        for c in [coin, *futs]:
            if c is None:
                continue
            tt = c.snapshot().get("total") or {}
            trades += tt.get("n", 0)
            net += tt.get("net_krw", 0.0)
        if trades >= 5 and net > 0:
            out.append({"key": "coin_info", "level": "info", "from": "", "to": "",
                        "title": f"코인 페이퍼 누적 +{_man(net)} ({int(trades)}건)",
                        "detail": "코인은 아직 가상 매매만 합니다. 실거래가 연결되기 전까지는 자금을 옮길 대상이 아닙니다.",
                        "action": None})

        now = time.time()
        dm = self.state["dismissed"]
        for k in [k for k, until in dm.items() if until < now]:
            dm.pop(k, None)
        self.items = [i for i in out if i["key"] not in dm]
        self.at = now
        return self.items

    def new_for_today(self, day: str) -> list[dict]:
        """오늘 아직 알리지 않은 '옮기기·경고' 제안 (텔레그램은 제안마다 하루 한 번만)."""
        n = self.state["notified"]
        fresh = [i for i in self.items if i["level"] in ("move", "warn") and n.get(i["key"]) != day]
        for i in fresh:
            n[i["key"]] = day
        if fresh:
            self._save()
        return fresh

    def view(self) -> dict:
        return {"items": self.items, "at": self.at}
