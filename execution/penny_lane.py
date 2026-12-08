"""동전주 탭 운영: 가상 매매는 항상, 조건을 모두 넘으면 자동으로 실거래로 올리고, 나빠지면 내린다.

올리는 조건 (모두):
- 메인 단타가 실거래 모드 (토스 주문이 켜진 실행)
- 자동 판단(리플레이)이 검증된 전략을 골랐다: 20거래일 이상 · 합계 + · 앞·뒤 절반 모두 + · 신뢰도 80% · 거래한 날 8일
- 가상 매매가 20거래일 이상 돌았고, 최근 20거래일 가상 손익이 + 이며 그 사이 낙폭이 운용 몫의 6% 미만
- 실거래에서 내려온 지 10일이 지났다
내리는 조건 (하나라도): 실거래 손익이 올라간 뒤 고점보다 운용 몫의 8% 넘게 빠짐 · 자동 판단이 이틀 연속 검증 실패 ·
메인 단타가 실거래가 아님. 바꾸는 때는 장이 닫혀 있고 보유·미체결이 없을 때만 (장중에 엔진을 갈아 끼우지 않는다).
운용 몫: 총자산의 5% (탭마다). 총자산을 모르면 국내 50만원 · 미국 $350.
"""
from __future__ import annotations

import asyncio
import contextvars
import json
import logging
import time
from datetime import date
from pathlib import Path

log = logging.getLogger("main")

PROMOTE_DAYS = 20
PROMOTE_MAX_DD = 0.06
PROMOTE_MIN_TRADE_DAYS = 5
DEMOTE_DD = 0.08
COOLDOWN_DAYS = 10
DEFAULT_SHARE = 0.05
FALLBACK_CAP = {"KR": 500_000.0, "US": 350.0}


def _days_between(a: str, b: str) -> int:
    return (date.fromisoformat(b) - date.fromisoformat(a)).days


def _mdd(vals: list[float]) -> float:
    eq = pk = mdd = 0.0
    for v in vals:
        eq += v
        pk = max(pk, eq)
        mdd = max(mdd, pk - eq)
    return mdd


def promote_check(run_days: list[str], daily: dict[str, float], capital: float, proven: bool, live_ok: bool,
                  demoted_at: str | None, today: str) -> tuple[bool, str]:
    """daily: 날짜 → 가상 매매 순손익 (거래한 날만). run_days: 가상 매매가 장 마감까지 돈 날."""
    if not live_ok:
        return False, "메인 단타가 실거래가 아니라 가상 매매만 합니다"
    if not proven:
        return False, "리플레이 검증을 넘은 전략이 아직 없습니다 (20거래일 · 앞뒤 절반 모두 이익 · 신뢰도 80%)"
    if demoted_at and _days_between(demoted_at, today) < COOLDOWN_DAYS:
        return False, f"실거래에서 내려온 지 {_days_between(demoted_at, today)}일 (10일 뒤 다시 봅니다)"
    days = sorted(set(run_days))[-PROMOTE_DAYS:]
    if len(days) < PROMOTE_DAYS:
        return False, f"가상 매매 {len(days)}/{PROMOTE_DAYS}거래일"
    vals = [daily.get(d, 0.0) for d in days]
    net = sum(vals)
    traded = sum(1 for d in days if d in daily)
    if traded < PROMOTE_MIN_TRADE_DAYS:
        return False, f"최근 {PROMOTE_DAYS}거래일 중 거래한 날 {traded}일 (5일 이상 필요)"
    if net <= 0:
        return False, f"최근 {PROMOTE_DAYS}거래일 가상 손익 {net:+,.2f} (이익이어야 실거래)"
    dd = _mdd(vals)
    if capital > 0 and dd > PROMOTE_MAX_DD * capital:
        return False, f"최근 {PROMOTE_DAYS}거래일 가상 낙폭 {dd / capital * 100:.1f}% (6% 미만이어야 실거래)"
    return True, f"최근 {PROMOTE_DAYS}거래일 가상 {net:+,.2f} · 낙폭 {(dd / capital * 100) if capital else 0:.1f}% · 리플레이 검증 통과"


def demote_check(live_daily: dict[str, float], since: str, capital: float, proven_streak_bad: int,
                 live_ok: bool) -> tuple[bool, str]:
    if not live_ok:
        return True, "메인 단타가 실거래가 아니라 동전주도 가상으로 돌립니다"
    if proven_streak_bad >= 2:
        return True, "자동 판단이 이틀 연속 검증을 넘는 전략을 찾지 못했습니다"
    vals = [v for d, v in sorted(live_daily.items()) if d >= since]
    eq = pk = 0.0
    for v in vals:
        eq += v
        pk = max(pk, eq)
    if capital > 0 and pk - eq > DEMOTE_DD * capital:
        return True, f"실거래 손익이 고점보다 운용 몫의 {(pk - eq) / capital * 100:.1f}% 빠졌습니다 (8% 기준)"
    return False, ""


class PennyLanes:
    def __init__(self, runner, data_dir: Path):
        self.r = runner
        self.path = Path(data_dir) / "lane_penny.json"
        self.engines: dict = {}
        self.st: dict = {}
        self._view: dict[str, dict] = {}
        self._lock = asyncio.Lock()
        self._load()

    # ------------------------------------------------------------------ 상태 파일
    def _load(self) -> None:
        try:
            self.st = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            self.st = {}

    def _save(self) -> None:
        try:
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self.st, ensure_ascii=False), encoding="utf-8")
            tmp.replace(self.path)
        except OSError as e:
            log.warning("동전주 탭 상태 저장 실패: %s", e)

    def lane(self, m: str) -> dict:
        x = self.st.setdefault(m, {})
        x.setdefault("mode", "paper")
        x.setdefault("share", DEFAULT_SHARE)
        x.setdefault("run_days", [])
        x.setdefault("since", None)
        x.setdefault("demoted_at", None)
        x.setdefault("bad", 0)
        x.setdefault("why", "")
        x.setdefault("checked", "")
        return x

    # ------------------------------------------------------------------ 돈
    def capital(self, m: str) -> float | None:
        """운용 몫: 총자산 × 비율. 미국은 달러로 (미국 엔진 환율)."""
        x = self.lane(m)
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

    def reserve(self, m: str) -> float:
        """메인 단타 실거래가 남겨 둘 돈: 동전주 실거래 몫 중 아직 안 쓴 만큼."""
        e = self.engines.get(m)
        if e is None or not getattr(e, "lane_live", False):
            return 0.0
        used = sum((p.last_price or p.avg_price) * p.qty for p in e.pf.positions.values())
        return max(0.0, float(e.s.risk.capital) - used)

    # ------------------------------------------------------------------ 엔진
    def _live_ok(self, m: str) -> bool:
        sh = getattr(self.r, "_shared", None)
        main = (getattr(self.r, "engines", {}) or {}).get(m)
        return bool(sh is not None and getattr(sh, "trading_enabled", False) and main is not None and main.mode == "live")

    def _proven(self, m: str) -> bool:
        from config.settings import DATA_DIR
        try:
            body = json.loads((DATA_DIR / f"active_params_{m.lower()}_penny.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return False
        return bool(body.get("proven"))

    async def start(self, m: str, live: bool = False):
        from config.settings import load_settings
        from broker.toss_client import REQ_PRIO
        from engine import Engine
        main = self.r.engines[m]
        s = load_settings("live" if live else "paper", market=m, lane="penny")
        s.ui_port = self.r.settings.ui_port
        s.secrets = main.s.secrets
        e = Engine(s, md=self.r._shared, trading=self.r._shared if live else None, shadow=True, variant="penny",
                   lane_live=live)
        e.peer = main
        e.others_busy = main.others_busy
        if e.tuner is not None:
            # 같은 시장 메인 단타의 전략 계산이 먼저 (PC 부담·토스 호출을 나눠 쓰지 않게)
            e.tuner.busy = lambda main=main: main.others_busy() or bool(main._tune_task and not main._tune_task.done())
        e.lane_info = lambda m=m: self._view.get(m)
        cap = self.capital(m)
        if e.db.kv_get("lane_manual_capital"):
            pass
        elif cap:
            if abs(float(e.s.risk.capital) - cap) > max(1e-6, cap * 0.02) and not e.pf.positions:
                e._set_shadow_capital(cap)
        elif e.db.kv_get("shadow_capital") is None:
            e._set_shadow_capital(FALLBACK_CAP[m])
        ctx = contextvars.copy_context()
        ctx.run(REQ_PRIO.set, 6)                      # 토스 조회는 메인 단타·페이퍼·후보보다 뒤에
        await asyncio.get_running_loop().create_task(e.start(), context=ctx)
        self.engines[m] = e
        if live:
            main.cash_reserve = lambda m=m: self.reserve(m)
        self._refresh_view(m)
        log.warning("%s 동전주 탭을 켰습니다 (%s, 운용 %s)", m, "실거래" if live else "가상 매매", e.s.risk.capital)
        return e

    async def stop(self, m: str) -> None:
        e = self.engines.pop(m, None)
        main = (getattr(self.r, "engines", {}) or {}).get(m)
        if main is not None:
            main.cash_reserve = lambda: 0.0
        if e is not None:
            await e.stop()

    async def stop_all(self) -> None:
        for m in list(self.engines):
            await self.stop(m)

    # ------------------------------------------------------------------ 주기 점검 (5분마다)
    async def ensure(self) -> None:
        if getattr(self.r, "_shared", None) is None:
            return
        async with self._lock:
            for m in list(self.r.engines):
                try:
                    await self._ensure_one(m)
                except Exception:  # noqa: BLE001
                    log.warning("%s 동전주 탭 점검 실패 (5분 뒤 다시)", m, exc_info=True)
            self._save()

    async def _ensure_one(self, m: str) -> None:
        x = self.lane(m)
        e = self.engines.get(m)
        want_live = x["mode"] == "live" and self._live_ok(m)
        if e is None:
            await self.start(m, live=want_live)
            return
        flat = not e.pf.positions and not e.om.active_orders()
        closed = not e._is_market_hours()
        # 운용 몫 따라가기 (보유 없을 때만, 사용자가 직접 정했으면 그대로)
        cap = self.capital(m)
        if cap and flat and not e.db.kv_get("lane_manual_capital") and abs(float(e.s.risk.capital) - cap) > cap * 0.02:
            e._set_shadow_capital(cap)
        today = e.clock.now().astimezone(e.tz).date().isoformat()
        if e.phase.value == "AFTER" and not e.lane_live and today not in x["run_days"]:
            x["run_days"] = (x["run_days"] + [today])[-60:]           # 장 마감까지 가상 매매가 돈 날
        if closed and flat and x["checked"] != today and e.phase.value in ("AFTER", "CLOSED") and not (e._tune_task and not e._tune_task.done()):
            x["checked"] = today
            self._decide(m, e, x, today)
        if x["mode"] == "live" and not self._live_ok(m):
            x.update(mode="paper", why="메인 단타가 실거래가 아니라 동전주도 가상으로 돌립니다", bad=0)   # 성적 문제가 아니라 대기 없이
        want_live = x["mode"] == "live" and self._live_ok(m)
        if want_live != bool(e.lane_live) and closed and flat:
            await self.stop(m)
            await self.start(m, live=want_live)
            self._notify(m, x)
        self._refresh_view(m)

    def _decide(self, m: str, e, x: dict, today: str) -> None:
        proven = self._proven(m)
        if x["mode"] == "live":
            x["bad"] = 0 if proven else x["bad"] + 1
            live_daily = {d["day"]: d["net"] for d in e.db.daily_summary(120)}
            down, why = demote_check(live_daily, x.get("since") or today, float(e.s.risk.capital), x["bad"], self._live_ok(m))
            if down:
                x.update(mode="paper", demoted_at=today, why=why, bad=0)
                log.warning("%s 동전주 탭을 가상 매매로 내립니다: %s", m, why)
            else:
                x["why"] = "실거래 유지: 조건 정상"
            return
        from storage.logger_db import LoggerDB
        db = LoggerDB(e.s.db_path, "paper") if e.mode != "paper" else e.db
        daily = {d["day"]: d["net"] for d in db.daily_summary(120)}
        ok, why = promote_check(x["run_days"], daily, float(e.s.risk.capital), proven, self._live_ok(m),
                                x.get("demoted_at"), today)
        x["why"] = why
        if ok:
            x.update(mode="live", since=today, bad=0)
            log.warning("%s 동전주 탭을 실거래로 올립니다: %s", m, why)

    def _notify(self, m: str, x: dict) -> None:
        name = "국내" if m == "KR" else "미국"
        text = (f"{name} 동전주 탭을 실거래로 올렸습니다\n{x['why']}" if x["mode"] == "live"
                else f"{name} 동전주 탭을 가상 매매로 내렸습니다\n{x['why']}")
        send = getattr(self.r, "_tg_send", None)
        if send is not None:
            asyncio.ensure_future(send("LANE", [text]))

    # ------------------------------------------------------------------ 화면
    def _refresh_view(self, m: str) -> None:
        x = self.lane(m)
        e = self.engines.get(m)
        live = bool(e is not None and e.lane_live)
        n = len(set(x["run_days"]))
        self._view[m] = {
            "mode": "live" if live else "paper", "share": x["share"],
            "capital": float(e.s.risk.capital) if e is not None else None,
            "run_days": n, "need_days": PROMOTE_DAYS, "proven": self._proven(m), "why": x["why"],
            "demoted_at": x.get("demoted_at"), "since": x.get("since"),
            "text": (f"동전주 실거래 중 (총자산의 {x['share'] * 100:.0f}%) · {x['why']}" if live else
                     f"동전주 가상 매매 (총자산의 {x['share'] * 100:.0f}%) · 실거래 조건: " + (x["why"] or f"가상 매매 {n}/{PROMOTE_DAYS}거래일")),
            "at": time.time(),
        }

    def view(self, m: str) -> dict | None:
        return self._view.get(m)

    def set_share(self, m: str, share: float) -> dict:
        if not 0.01 <= share <= 0.3:
            return {"ok": False, "msg": "1%~30% 사이로 정해 주세요"}
        self.lane(m)["share"] = share
        e = self.engines.get(m)
        if e is not None:
            e.db.kv_set("lane_manual_capital", False)
        self._save()
        return {"ok": True, "msg": f"총자산의 {share * 100:.0f}% 로 바꿨습니다 (보유가 없을 때 반영)"}

