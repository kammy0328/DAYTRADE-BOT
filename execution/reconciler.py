"""잔고·미체결 대사(Reconciliation) + WS 상태 감시.

10~30초 주기로 브로커의 실제 보유수량/미체결 주문을 조회해 내부 장부와 비교한다.
- 봇 수량 = 브로커 보유수량 − 베이스라인(봇 시작 전부터 보유하던 수량)
- 불일치 시 경고 로그 + 안전 모드(신규 진입 차단). 2회 연속 일치하면 안전 모드 해제
- 브로커 기준으로 내부 수량 보정 (브로커가 진실의 원천)
- 내부적으로는 '진행 중'인데 브로커 미체결 목록에 없는 주문은 상세 조회로 최종 상태 반영
"""
from __future__ import annotations

import logging
from datetime import datetime

from broker.base_client import BrokerError, TradingClient
from core.models import Position
from core.repeat_log import first_warn
from execution.order_manager import OrderManager
from execution.portfolio import Portfolio
from execution.risk_manager import RiskManager

log = logging.getLogger("reconcile")


class Reconciler:
    def __init__(self, settings, broker: TradingClient, portfolio: Portfolio, orders: OrderManager,
                 risk: RiskManager, clock, db=None, events=None, name_of=None):
        self.s = settings
        self.broker = broker
        self.pf = portfolio
        self.om = orders
        self.risk = risk
        self.clock = clock
        self.db = db
        self.events = events
        self.name_of = name_of or (lambda s: s)
        self.mismatch_streak = 0
        self.ok_streak = 0
        self.last_run: datetime | None = None
        self.last_result: dict = {}
        self.on_alert = None

    def _log(self, level: str, msg: str) -> None:
        now = self.clock.now()
        if self.db:
            self.db.log_event(now, level, "reconcile", msg)
        if self.events:
            self.events.publish("log", {"ts": now.isoformat(), "level": level, "cat": "reconcile", "msg": msg})

    async def snapshot_baseline(self) -> dict[str, int]:
        """장 시작 전(또는 봇 최초 실행 시) 보유 수량을 베이스라인으로 저장."""
        holds = await self.broker.get_holdings(market=self.s.market)
        base = {h.symbol: h.qty for h in holds}
        # 봇이 이미 보유 중인 포지션 수량은 베이스라인에서 제외
        for sym, p in self.pf.positions.items():
            base[sym] = max(0, base.get(sym, 0) - p.qty)
        self.pf.baseline = base
        return base

    ignore: set = set()        # 주문 테스트 중인 종목: 잔고 대조·인수에서 제외
    bot_net = None             # 종목 → 봇 주문으로 늘어난 수량 (12-11: 이걸 넘는 보유는 사용자가 토스에서 산 것)
    on_change = None           # 봇 포지션 수량이 밖에서 바뀌었을 때 (서버측 비상 손절 수량 다시 맞춤)
    skip = None                # 같은 계좌의 다른 엔진(동전주 탭 실거래)이 표시한 종목을 주는 함수: 대조·인수에서 제외
    adopt_only = None          # 이 함수가 주는 종목만 인수 (동전주 탭 실거래: 자기 표시 종목만)

    def _external_exit(self, sym: str, p, qty: int, now) -> None:
        """봇이 내지 않은 매도로 줄어든 수량을 '토스에서 직접 매도'(MANUAL) 거래로 기록. 가격은 마지막 시세 (토스 체결가와 조금 다를 수 있음)."""
        from core.models import ExitReason
        px = float(getattr(p, "last_price", 0) or p.avg_price)
        cost = 0.0
        try:
            cost = float(self.pf.est_exit_cost(px, qty, sym))
        except Exception:  # noqa: BLE001
            pass
        cid = f"ext-{sym}-{int(now.timestamp())}"
        self.pf.apply_exit_fill(cid, sym, qty, px, cost, 0.0, ExitReason.MANUAL, now)
        t = self.pf.finalize_exit(cid, now)
        if t is not None and self.db is not None:
            try:
                self.db.insert_trade(t)
            except Exception:  # noqa: BLE001
                first_warn(log, "외부 매도 기록 실패")
        self._log("info", f"{self.name_of(sym)} {qty}주가 봇 주문 없이 줄었습니다 (토스에서 직접 매도 또는 비상 손절) "
                          f"→ 거래 기록에 남김 · 기준가 {px:,.0f}")

    async def run(self) -> dict:
        now = self.clock.now()
        self.last_run = now
        try:
            holds = await self.broker.get_holdings(market=self.s.market)
            open_orders = [o for o in await self.broker.get_open_orders()
                           if (o.symbol[:1].isdigit() and len(o.symbol) == 6) == (self.s.market == "KR")]
        except BrokerError as e:
            self._log("warn", f"대사 조회 실패: {e.code}")
            return {"ok": False, "error": e.code}

        issues: list[str] = []
        broker_qty = {h.symbol: h.qty for h in holds}
        broker_avg = {h.symbol: h.avg_price for h in holds}
        open_ids = {o.broker_id for o in open_orders}

        # 1) 내부 진행 중 주문이 브로커 미체결 목록에 없으면 → 상세 조회로 최종 상태 반영
        for o in self.om.active_orders():
            if o.broker_id and o.broker_id not in open_ids:
                await self.om._refresh(o)

        # 진행 중 주문이 있는 종목은 체결 반영 지연 가능성이 있어 수량 비교에서 제외
        busy = {o.symbol for o in self.om.active_orders()} | set(self.ignore)
        if self.skip is not None:
            busy |= set(self.skip())
        only = set(self.adopt_only()) if self.adopt_only is not None else None

        # 2) 봇 포지션 수량 비교
        for sym, p in list(self.pf.positions.items()):
            if sym in busy:
                continue
            bq = self.pf.bot_qty_from_broker(sym, broker_qty.get(sym, 0))
            if bq > p.qty:
                # 12-11: 봇이 들고 있는 종목을 사용자가 토스에서 더 샀다 → 늘어난 수량은 사용자 주식 (봇이 팔지 않음)
                extra = bq - p.qty
                self.pf.baseline[sym] = self.pf.baseline.get(sym, 0) + extra
                self._log("info", f"{self.name_of(sym)} 토스에서 직접 산 {extra}주는 사용자 주식으로 봅니다 (봇이 팔지 않음)")
            elif bq < p.qty:
                # 토스에서 직접 팔았거나 서버측 비상 손절이 체결됨 → 판 만큼 거래 기록으로 남김 (예전엔 기록 없이 지워 손익이 어긋남)
                self._external_exit(sym, p, p.qty - bq, now)
                if self.on_change:
                    self.on_change(sym)
        # 3) 브로커에는 있는데 봇 장부에 없는 '봇 몫' 수량 (재시작 직후 등) → 봇 주문으로 설명되는 만큼만 인수
        for sym, q in broker_qty.items():
            if sym in self.pf.positions or sym in busy or (only is not None and sym not in only):
                continue
            bq = self.pf.bot_qty_from_broker(sym, q)
            if bq > 0 and self.bot_net is not None:
                # 12-11: 장중에 토스에서 직접 산 066910 583주를 봇 몫으로 인수해 4분 뒤 팔았다
                mine = min(bq, max(0, int(self.bot_net(sym))))
                if mine < bq:
                    self.pf.baseline[sym] = self.pf.baseline.get(sym, 0) + (bq - mine)
                    self._log("info", f"{self.name_of(sym)} 토스에서 직접 산 {bq - mine}주는 사용자 주식으로 봅니다 (봇이 팔지 않음)")
                bq = mine
            if bq > 0:
                issues.append(f"{self.name_of(sym)} 미등록 보유 {bq}주 → 관리 대상으로 인수")
                avg = broker_avg.get(sym, 0.0)
                stop = avg * (1 - self.s.risk.stop_loss_pct)
                self.pf.positions[sym] = Position(sym, self.name_of(sym), bq, avg, now, initial_qty=bq,
                                                  peak_price=avg, stop_price=stop, initial_stop=stop, adopted=True)

        if issues:
            self.mismatch_streak += 1
            self.ok_streak = 0
            for msg in issues:
                self._log("warn", f"대사 불일치: {msg}")
            if self.s.execution.mismatch_safe_mode and not self.risk.safe_mode:
                self.risk.safe_mode = "잔고 불일치"
                if self.on_alert:
                    self.on_alert("SAFE_MODE", "잔고 불일치로 안전 모드에 들어갔습니다: " + "; ".join(issues))
        else:
            self.ok_streak += 1
            self.mismatch_streak = 0
            if self.risk.safe_mode == "잔고 불일치" and self.ok_streak >= 2:
                self.risk.safe_mode = ""
                self._log("info", "대사 정상화 — 안전 모드 해제")
        self.last_result = {"ok": not issues, "issues": issues, "at": now.isoformat(),
                            "broker_positions": len(holds), "open_orders": len(open_orders)}
        return self.last_result
