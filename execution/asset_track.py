"""전체 자산 기록: 실제 토스 계좌(국내·미국 현금 + 모든 보유 종목)가 얼마나 불어났는지.

입금·출금·환전은 수익이 아니므로 빼고 센다. 토스 API 는 입출금 내역을 주지 않아서 아래처럼 추정한다.
- 봇이 아무것도 들고 있지 않을 때만(단타는 장 마감에 모두 정리) 30분마다 '기준점'을 찍는다.
- 두 기준점 사이 자산 변화 = 투자 손익 + 입출금.
  투자 손익 = 계속 들고 있던 주식의 가격 변화 + 새로 산 주식의 (지금가 - 평균단가)
            + 그 사이 끝난 봇 실거래 손익 + 달러 현금의 환율 변화
  나머지가 입출금(추정). 아주 작은 나머지(수수료·반올림)는 손익으로 둔다.
수익률은 기준점마다 이어 붙인 시간가중 수익률이라 입금 시점에 흔들리지 않는다.
페이퍼·코인 가상 매매는 실제 돈이 아니라서 넣지 않는다.
"""
from __future__ import annotations

import json
import logging
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

log = logging.getLogger("assets")

KST = timezone(timedelta(hours=9))
CHECK_EVERY_S = 30 * 60        # 기준점 간격
FRESH_S = 15 * 60              # 잔고·보유 조회가 이보다 오래되면 기준점을 찍지 않는다
NOISE_MIN = 5_000.0            # 이보다 작은 나머지는 입출금이 아니라 수수료·반올림으로 본다
NOISE_PCT = 0.0005
KEEP_DAYS = 1500
DD_LEVELS = (0.05, 0.10, 0.15, 0.20, 0.30)   # 고점 대비 이만큼 줄면 한 번씩 알림 (입출금은 빼고 투자 수익률 기준)


def _ts(iso: str | None) -> float | None:
    try:
        return datetime.fromisoformat(iso).timestamp() if iso else None
    except (TypeError, ValueError):
        return None


def _day(t: float) -> str:
    return datetime.fromtimestamp(t, KST).date().isoformat()


def current(engines: dict, now: float | None = None) -> dict | None:
    """지금 계좌 전체 (원화). 국내·미국 계좌 조회가 아직 없으면 None."""
    now = now or time.time()
    kr, us = engines.get("KR"), engines.get("US")
    if kr is None:
        return None
    ka = kr.account or {}
    if ka.get("stock_cash") is None or ka.get("virtual") or "stock_holds" not in ka:
        return None
    fresh = _ts(ka.get("stock_at")) or 0            # 현금·보유를 같은 순간에 읽은 값만 쓴다
    holds: dict[str, list[float]] = {}
    for s, (q, p, a) in ka["stock_holds"].items():
        holds[f"KR:{s}"] = [float(q), float(p), float(a)]
    cash_krw = float(ka["stock_cash"])
    usd, fx = 0.0, None
    if us is not None:
        ua = us.account or {}
        fx = us.fx_krw
        if ua.get("stock_cash") is None or "stock_holds" not in ua or not fx:
            return None
        fresh = min(fresh, _ts(ua.get("stock_at")) or 0)
        usd = float(ua["stock_cash"])
        for s, (q, p, a) in ua["stock_holds"].items():
            holds[f"US:{s}"] = [float(q), float(p) * fx, float(a) * fx]
    total = cash_krw + usd * (fx or 0) + sum(q * p for q, p, _ in holds.values())
    return {"t": now, "total": total, "cash_krw": cash_krw, "usd": usd, "fx": fx, "holds": holds,
            "fresh": now - fresh <= FRESH_S}


def bot_flat(engines: dict) -> bool:
    """실거래 봇이 아무것도 들고 있지 않고 걸어 둔 주문도 없을 때 (기준점을 찍어도 되는 때)."""
    for e in engines.values():
        if e.mode != "live":
            continue
        if e.pf.positions or e.om.active_orders():
            return False
    return True


def bot_net_between(engines: dict, t0: float, t1: float, fx: float | None) -> float:
    """두 시각 사이에 끝난 봇 실거래 순손익 (원화)."""
    total = 0.0
    since = (datetime.fromtimestamp(t0, KST) - timedelta(days=2)).date().isoformat()
    for m, e in engines.items():
        if e.mode != "live":
            continue
        k = 1.0 if m == "KR" else (fx or 0.0)
        try:
            rows = e.db._query("SELECT exit_time, net FROM trades WHERE mode='live' AND day>=?", (since,))
        except Exception:  # noqa: BLE001
            continue
        for r in rows:
            t = _ts(r["exit_time"])
            if t is not None and t0 < t <= t1:
                total += float(r["net"] or 0) * k
    return total


def split_parts(prev: dict, cur: dict, bot_net: float) -> tuple[dict, float]:
    """두 기준점 사이 투자 손익을 나눠서: 보유 주식 가격(stock) · 환율(fx: 달러 현금 + 미국 주식) · 봇 실거래 실현(bot) ·
    설명 안 되는 작은 나머지(other, 수수료·반올림). 큰 나머지는 입출금(flow)."""
    stock = fx = 0.0
    f0, f1 = prev.get("fx"), cur.get("fx")
    for k, (q1, p1, a1) in cur["holds"].items():
        q0, p0, _ = prev["holds"].get(k, (0.0, p1, a1))
        keep = min(q0, q1)
        if k.startswith("US:") and f0 and f1:
            # 미국 주식 원화 값 변화 = 달러 가격 변화 × 지금 환율 + 예전 달러 가격 × 환율 변화
            u0, u1 = p0 / f0, p1 / f1
            stock += keep * (u1 - u0) * f1
            fx += keep * u0 * (f1 - f0)
        else:
            stock += keep * (p1 - p0)
        if q1 > q0:                                  # 새로 산 몫: 산 값(평균단가 근사)에서 지금까지
            stock += (q1 - q0) * (p1 - a1)
    if f0 and f1:
        fx += prev.get("usd", 0.0) * (f1 - f0)      # 달러 현금
    parts = {"stock": stock, "fx": fx, "bot": bot_net, "other": 0.0}
    flow = (cur["total"] - prev["total"]) - (stock + fx + bot_net)
    if abs(flow) < max(NOISE_MIN, abs(prev["total"]) * NOISE_PCT):
        parts["other"], flow = flow, 0.0
    return parts, flow


def split_change(prev: dict, cur: dict, bot_net: float) -> tuple[float, float]:
    """두 기준점 사이 자산 변화를 (투자 손익, 입출금 추정) 으로 나눈다."""
    parts, flow = split_parts(prev, cur, bot_net)
    return sum(parts.values()), flow


class AssetTracker:
    def __init__(self, data_dir: Path):
        self.path = Path(data_dir) / "asset_history.json"
        self.st: dict = {"start": None, "last": None, "gain": 0.0, "flow": 0.0, "twr": 0.0, "flows": [], "days": {}}
        try:
            self.st.update(json.loads(self.path.read_text(encoding="utf-8")))
        except (OSError, ValueError):
            pass
        self.now_view: dict | None = None
        self.fx_now: dict | None = None             # 지금 달러 노출 (fx_exposure)
        self.alerts: list[str] = []           # Runner 가 가져가 텔레그램으로 보낸다

    def _save(self) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self.st, ensure_ascii=False), encoding="utf-8")
            tmp.replace(self.path)
        except OSError as e:
            log.warning("자산 기록 저장 실패: %s", e)

    def update(self, engines: dict, now: float | None = None) -> bool:
        """5분마다 부른다. 기준점을 새로 찍었으면 True."""
        cur = current(engines, now)
        if cur is None:
            return False
        self.now_view = {"t": cur["t"], "total": cur["total"]}
        self.fx_now = fx_exposure(cur)
        last = self.st.get("last")
        if not cur["fresh"] or not bot_flat(engines):
            return False
        if last and cur["t"] - last["t"] < CHECK_EVERY_S:
            return False
        if last is None:
            self.st["start"] = {"t": cur["t"], "total": cur["total"]}
            log.info("전체 자산 기록 시작: %s원", f"{cur['total']:,.0f}")
        else:
            net = bot_net_between(engines, last["t"], cur["t"], cur.get("fx"))
            parts, flow = split_parts(last, cur, net)
            gain = sum(parts.values())
            acc = self.st.setdefault("parts", {"stock": 0.0, "fx": 0.0, "bot": 0.0, "other": 0.0})
            for k, v in parts.items():
                acc[k] = acc.get(k, 0.0) + v
            if last["total"] > 0:
                self.st["twr"] = (1 + self.st["twr"]) * (1 + gain / last["total"]) - 1
            self.st["gain"] += gain
            self.st["flow"] += flow
            self._check_drawdown()
            if flow:
                self.st["flows"] = (self.st["flows"] + [{"t": cur["t"], "amount": flow}])[-60:]
                log.info(f"입출금으로 보이는 변화 {flow:+,.0f}원 (투자 손익과 따로 셈)")
        self.st["last"] = {k: cur[k] for k in ("t", "total", "cash_krw", "usd", "fx", "holds")}
        start = self.st["start"]["total"]
        self.st["days"][_day(cur["t"])] = {"total": round(cur["total"]), "principal": round(start + self.st["flow"]),
                                           "gain": round(self.st["gain"])}
        if len(self.st["days"]) > KEEP_DAYS:
            for d in sorted(self.st["days"])[:-KEEP_DAYS]:
                del self.st["days"][d]
        self._save()
        return True

    def _check_drawdown(self) -> None:
        idx = 1 + self.st["twr"]
        peak = max(float(self.st.get("peak") or 1.0), idx)
        if peak > float(self.st.get("peak") or 1.0):
            self.st["dd_level"] = 0.0                    # 새 고점: 알림 단계 처음부터
        self.st["peak"] = peak
        dd = idx / peak - 1
        done = float(self.st.get("dd_level") or 0.0)
        hit = [lv for lv in DD_LEVELS if -dd >= lv > done]
        if hit:
            lv = max(hit)
            self.st["dd_level"] = lv
            self.alerts.append(f"전체 자산이 투자 수익 기준으로 고점보다 {abs(dd) * 100:.1f}% 줄었습니다 (입출금은 빼고 계산). "
                               "운용 금액과 장기 투자 비중을 점검해 보세요.")
            log.warning("전체 자산 고점 대비 %.1f%%", dd * 100)

    def view(self) -> dict | None:
        st = self.st
        if not st.get("start"):
            return {"ready": False, "now": self.now_view}
        last = st["last"]
        return {"ready": True, "now": self.now_view, "start_day": _day(st["start"]["t"]), "start_total": st["start"]["total"],
                "total": last["total"], "at": last["t"], "gain": st["gain"], "flow": st["flow"], "twr": st["twr"],
                "principal": st["start"]["total"] + st["flow"],
                "parts": {**(st.get("parts") or {}), "earlier": st["gain"] - sum((st.get("parts") or {}).values())},
                "dd": (1 + st["twr"]) / max(float(st.get("peak") or 1.0), 1 + st["twr"]) - 1,
                "flows": st["flows"][-5:][::-1],
                "days": [[d, v["total"], v["principal"]] for d, v in sorted(st["days"].items())]}


def fx_exposure(cur: dict | None) -> dict | None:
    """지금 달러로 들고 있는 것: 현금 · 미국 주식(달러) · 합계 · 자산 중 비중 · 환율 10원당 원화 변화."""
    if not cur or not cur.get("fx"):
        return None
    f = cur["fx"]
    stock_usd = sum(q * p / f for k, (q, p, _) in cur["holds"].items() if k.startswith("US:"))
    usd = cur.get("usd", 0.0) + stock_usd
    tot = cur.get("total") or 0.0
    return {"fx": f, "cash_usd": cur.get("usd", 0.0), "stock_usd": stock_usd, "usd": usd,
            "krw": usd * f, "share": (usd * f / tot) if tot else 0.0, "per10": usd * 10}
