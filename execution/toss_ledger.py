"""토스 기준 이번 달 실현손익 (12-11 요청): 토스 주문 내역(종료된 주문의 체결가·수수료·세금)으로
토스 앱과 같은 이동평균 방식으로 판매수익을 다시 계산하고, 판 주문이 누구 것인지로 나눈다.

- 단타 봇: 봇 장부(orders.broker_ids)에 있는 주문 · 주문 테스트
- 중기 추세·밤사이 보유: 그 기능이 낸 주문 (lane_trade 가 주문번호를 남김)
- 직접 매매: 그 밖 (토스 앱에서 직접 낸 주문, '내 주식' 손절 포함)

또 같은 날·같은 종목의 '단타 봇' 몫을 봇 장부의 순손익과 맞춰 보고, 차이가 크면 표시한다 (순손익 점검).
금액: 국내는 원, 미국은 달러 그대로 (토스 앱도 따로 보여 줌).
"""
from __future__ import annotations

import json
import logging
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

log = logging.getLogger("toss_ledger")
KST = timezone(timedelta(hours=9))
MAX_PAGES = 60


def _f(v) -> float:
    try:
        return float(v)
    except (TypeError, ValueError):
        return 0.0


def parse_closed(o: dict) -> dict | None:
    """종료된 주문 하나 → 체결 요약 (체결 없으면 None)."""
    ex = o.get("execution") or {}
    q = _f(ex.get("filledQuantity"))
    if q <= 0 or not o.get("orderId"):
        return None
    px = _f(ex.get("averageFilledPrice"))
    amt = _f(ex.get("filledAmount")) or px * q
    at = ex.get("filledAt") or o.get("orderedAt") or ""
    return {"id": o["orderId"], "sym": o.get("symbol") or "", "side": str(o.get("side") or "").upper(),
            "cur": o.get("currency") or "KRW", "qty": q, "px": px, "amt": amt,
            "comm": _f(ex.get("commission")), "tax": _f(ex.get("tax")), "at": at}


def realized(fills: list[dict]) -> list[dict]:
    """이동평균 판매수익. 매수 원가 = 체결금액 + 수수료 + 세금. 판매수익 = 판 금액 − 수수료 − 세금 − 수량 × 평균 원가.
    원가를 모르는 수량(조회 기간 전 보유)은 'missing' 으로 표시하고 그 몫은 손익에서 뺀다."""
    pos: dict[str, list[float]] = {}             # sym → [수량, 원가 합계]
    out = []
    for f in sorted(fills, key=lambda x: (x["at"], 0 if x["side"] == "BUY" else 1)):
        q_h, c_h = pos.get(f["sym"], [0.0, 0.0])
        if f["side"] == "BUY":
            pos[f["sym"]] = [q_h + f["qty"], c_h + f["amt"] + f["comm"] + f["tax"]]
            continue
        if f["side"] != "SELL":
            continue
        known = min(f["qty"], q_h)
        avg = c_h / q_h if q_h > 0 else 0.0
        share = known / f["qty"] if f["qty"] else 0.0
        net_in = (f["amt"] - f["comm"] - f["tax"]) * share
        pnl = net_in - known * avg
        pos[f["sym"]] = [q_h - known, c_h - known * avg]
        out.append({**f, "pnl": pnl, "avg": avg, "missing": f["qty"] - known})
    return out


def trade_day(at: str) -> str:
    try:
        return datetime.fromisoformat(at.replace("Z", "+00:00")).astimezone(KST).date().isoformat()
    except ValueError:
        return at[:10]


class TossLedger:
    def __init__(self, data_dir: Path):
        self.path = Path(data_dir) / "toss_orders.json"
        try:
            self.st = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            self.st = {}
        self.st.setdefault("orders", {})
        self.view_cache: dict = {}
        self.error = ""
        self.at = 0.0

    def save(self) -> None:
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.st, ensure_ascii=False), encoding="utf-8")
        tmp.replace(self.path)

    async def refresh(self, client, full: bool = False) -> int:
        """토스 종료 주문을 받아 쌓는다. 처음(또는 full)은 전체 기간, 그다음은 최근 5일만."""
        full = full or not self.st.get("full_day")
        params = {"status": "CLOSED", "limit": 100}
        if not full:
            params["from"] = (datetime.now(KST).date() - timedelta(days=5)).isoformat()
        n, cursor = 0, None
        for _ in range(MAX_PAGES):
            if cursor:
                params["cursor"] = cursor
            res = await client._request("GET", "/api/v1/orders", "ORDER_HISTORY", params=dict(params),
                                        account=True, priority=8)
            for o in (res or {}).get("orders", []) or []:
                f = parse_closed(o)
                if f is not None:
                    self.st["orders"][f["id"]] = f
                    n += 1
            cursor = (res or {}).get("nextCursor")
            if not (res or {}).get("hasNext") or not cursor:
                break
        if full:
            self.st["full_day"] = datetime.now(KST).date().isoformat()
        self.save()
        self.at = time.time()
        return n

    def compute(self, month: str, bot_ids: set[str], lane_ids: set[str],
                bot_net: dict[tuple[str, str], float] | None = None) -> dict:
        """month='2026-12'. bot_net: (날짜, 종목) → 봇 장부 순손익 (점검용, 국내만)."""
        sells = realized(list(self.st["orders"].values()))
        out = {}
        for mk, cur in (("KR", "KRW"), ("US", "USD")):
            rows = [s for s in sells if s["cur"] == cur and trade_day(s["at"]).startswith(month)]
            cat = {"bot": 0.0, "lane": 0.0, "mine": 0.0}
            by_sym: dict[str, dict] = {}
            for s in rows:
                k = "bot" if s["id"] in bot_ids else "lane" if s["id"] in lane_ids else "mine"
                cat[k] += s["pnl"]
                b = by_sym.setdefault(s["sym"], {"symbol": s["sym"], "pnl": 0.0, "n": 0, "bot": 0.0, "mine": 0.0, "lane": 0.0})
                b["pnl"] += s["pnl"]
                b["n"] += 1
                b[k] += s["pnl"]
            checks = []
            if bot_net is not None and mk == "KR":
                agg: dict[tuple[str, str], float] = {}
                for s in rows:
                    if s["id"] in bot_ids:
                        key = (trade_day(s["at"]), s["sym"])
                        agg[key] = agg.get(key, 0.0) + s["pnl"]
                for key in sorted(set(agg) | {k for k in bot_net if k[0].startswith(month)}):
                    t, a = agg.get(key, 0.0), bot_net.get(key, 0.0)
                    if abs(t - a) > max(100.0, 0.002 * abs(t) + 50):
                        checks.append({"day": key[0], "symbol": key[1], "toss": round(t), "app": round(a), "diff": round(a - t)})
            out[mk] = {"total": sum(cat.values()), **cat, "n": len(rows),
                       "rows": sorted(by_sym.values(), key=lambda r: r["pnl"]),
                       "missing": sorted({s["sym"] for s in rows if s["missing"] > 0}),
                       "checks": checks}
        out["month"] = month
        out["at"] = datetime.now(KST).isoformat(timespec="seconds")
        self.view_cache = out
        return out
