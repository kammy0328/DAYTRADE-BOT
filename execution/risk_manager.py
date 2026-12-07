"""리스크 관리: 킬 스위치, 진입 가능 여부, 포지션 사이징, 손절/트레일링/익절/타임컷.

순수 로직(동기)으로 작성해 단위 테스트가 쉽다. 주문 실행은 OrderManager 가 맡는다.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime, timedelta

from core.clock import Phase
from core.models import EntrySignal, ExitReason, ExitSignal, Position
from core.market import fmt_money, fmt_px
from core.ticks import round_to_tick, tick_size
from execution.portfolio import Portfolio


@dataclass
class KillState:
    active: bool = False
    reason: str = ""
    at: str = ""
    pnl_at_trigger: float = 0.0


class RiskManager:
    def __init__(self, settings, portfolio: Portfolio, clock):
        self.s = settings
        self.r = settings.risk
        self.pf = portfolio
        self.clock = clock
        self.kill = KillState()
        self.entries_today: dict[str, int] = {}
        self.consecutive_rejects = 0
        self.paused_until: datetime | None = None
        self.pause_reason = ""
        self.safe_mode = ""          # 대사 불일치 등 → 신규 진입 차단
        self.manual_pause = False    # 사용자 킬스위치 (해제할 때까지 신규 진입 없음)
        self.auto_hold = ""          # 자동 판단으로 오늘 관망 / 허용 IP 불일치 같은 자동 대기 사유
        self.avail_capital: float | None = None   # 토스 주문가능 기준 굴릴 수 있는 금액 (모르면 None)
        self.armed = True            # live 는 UI 에서 '실거래 시작'을 눌러야 True
        self.capital_override: float | None = None

    # ------------------------------------------------------------------ 기준 자본
    @property
    def capital(self) -> float:
        return self.capital_override or float(self.r.capital)

    def loss_limit_krw(self) -> float:
        return -abs(self.r.daily_loss_limit) * self.capital

    # ------------------------------------------------------------------ 킬 스위치
    def check_kill_switch(self) -> bool:
        """True 를 반환하면 '지금' 발동됨 (최초 1회)."""
        if self.kill.active:
            return False
        pnl = self.pf.daily_pnl()
        if pnl <= self.loss_limit_krw():
            self.trigger_kill(f"일일 손실 한도 도달 ({fmt_money(self.s.market, pnl)})", pnl)
            return True
        return False

    def trigger_kill(self, reason: str, pnl: float | None = None) -> None:
        self.kill = KillState(True, reason, self.clock.now().isoformat(),
                              self.pf.daily_pnl() if pnl is None else pnl)

    # ------------------------------------------------------------------ 주문 거부 보호
    def on_reject(self) -> bool:
        self.consecutive_rejects += 1
        if self.consecutive_rejects >= self.r.max_consecutive_rejects:
            self.paused_until = self.clock.now() + timedelta(seconds=self.r.reject_pause_s)
            self.pause_reason = f"주문 거부 {self.consecutive_rejects}회 연속"
            self.consecutive_rejects = 0
            return True
        return False

    def on_accept(self) -> None:
        self.consecutive_rejects = 0

    # ------------------------------------------------------------------ 진입 판단
    hold_symbols: set = set()     # 하락장 인버스 '보유' 모드 종목 (엔진이 설정)

    def entry_block(self, symbol: str, phase: Phase, has_active_order: bool) -> str:
        now = self.clock.now()
        if not self.armed:
            return "실거래 대기"
        if self.kill.active:
            return "킬 스위치"
        if self.manual_pause:
            return "정지됨 (사용자)"
        if self.auto_hold:
            return self.auto_hold
        if self.avail_capital is not None and self.avail_capital <= 0:
            return "토스 주문가능금액 없음"
        if self.safe_mode:
            return f"안전 모드: {self.safe_mode}"
        if self.paused_until and now < self.paused_until:
            return self.pause_reason
        if phase != Phase.TRADING:
            return f"진입 불가 시간 ({phase.label})"
        if self.r.daily_profit_lock_pct > 0 and self.pf.daily_pnl() >= self.r.daily_profit_lock_pct * self.capital:
            return "당일 목표 수익 달성 (신규 진입 중단)"
        if symbol in self.pf.positions:
            return "이미 보유"
        if has_active_order:
            return "진행 중 주문"
        if len(self.pf.positions) >= self.r.max_positions:
            return f"최대 보유 {self.r.max_positions}종목"
        lim = self.s.regime.inverse_max_entries if symbol in self.hold_symbols else self.s.strategy.max_entries_per_symbol
        if self.entries_today.get(symbol, 0) >= lim:
            return f"당일 진입 {lim}회 소진"
        return ""

    def initial_stop(self, sig: EntrySignal, entry: float, sec_type: str = "STOCK") -> float:
        r = self.r
        fixed = entry * (1 - r.stop_loss_pct)
        min_dist = entry * (1 - r.min_stop_pct)
        if r.stop_mode == "fixed":
            stop = fixed
        elif r.stop_mode == "swing" and sig.stop_hint:
            stop = min(sig.stop_hint - tick_size(sig.stop_hint, sec_type), min_dist)
        elif r.stop_mode == "atr" and sig.atr:
            stop = min(entry - r.atr_mult * sig.atr, min_dist)
        elif r.stop_mode == "orb":
            # ORB: 진입가 - 일봉 ATR × k (논문 기본 0.1). ATR 이 없으면 시초 구간 저가
            if sig.atr:
                stop = entry - r.orb_atr_frac * sig.atr
            else:
                stop = sig.stop_hint or fixed
            stop = min(stop, min_dist)
        else:  # fixed_or_swing: 둘 중 더 타이트한 쪽, 단 최소 손절폭 확보
            stop = fixed
            if sig.stop_hint:
                swing = sig.stop_hint - tick_size(sig.stop_hint, sec_type)
                stop = max(fixed, swing)
            stop = min(stop, min_dist)
        if r.min_stop_atr > 0 and sig.atr and r.stop_mode != "orb":
            stop = min(stop, entry - sig.atr * r.min_stop_atr)
        return float(round_to_tick(stop, "down", sec_type))

    def size(self, price: float, stop: float, buying_power: float) -> int:
        if price <= 0:
            return 0
        r = self.r
        budget = min(self.capital * r.max_weight, r.max_order_krw, buying_power * 0.98)
        qty = math.floor(budget / (price * (1 + r.commission_rate)))
        if r.risk_per_trade > 0 and stop and price > stop:
            risk_qty = math.floor(self.capital * r.risk_per_trade / (price - stop))
            qty = min(qty, risk_qty)
        return max(0, qty)

    def on_entry_filled(self, symbol: str) -> None:
        self.entries_today[symbol] = self.entries_today.get(symbol, 0) + 1

    # ------------------------------------------------------------------ 포지션 관리 (틱마다)
    def breakeven_price(self, p: Position, sec_type: str = "STOCK") -> float:
        buf = self.r.breakeven_buffer_pct or (self.pf.roundtrip_cost_pct(p.symbol) + 0.0002)
        return float(round_to_tick(p.avg_price * (1 + buf), "up", sec_type))

    def _evaluate_hold(self, p: Position, price: float, sec_type: str, atr: float | None) -> ExitSignal | None:
        """하락장 인버스 보유: 타임컷·부분익절 없이 고점에서 ATR×k 아래로 따라 올라가는 스톱만.
        (잠금 해제·장 마감 정리는 엔진이 따로 함)"""
        p.last_price = price
        if price > p.peak_price:
            p.peak_price = price
        k = self.s.regime.inverse_trail_atr
        dist = atr * k if atr else max(p.avg_price - p.initial_stop, 0)
        if dist > 0:
            trail = float(round_to_tick(p.peak_price - dist, "down", sec_type))
            if trail > p.stop_price:
                p.stop_price = trail
                if trail > p.initial_stop:
                    p.trail_active = True
        if p.stop_price and price <= p.stop_price:
            reason = ExitReason.TRAILING_STOP if p.stop_price > p.initial_stop else ExitReason.STOP_LOSS
            return ExitSignal(p.symbol, reason, p.qty, f"{fmt_px(p.symbol, price)} ≤ 스톱 {fmt_px(p.symbol, p.stop_price)}")
        return None

    def _evaluate_staged(self, p: Position, price: float, now: datetime, sec_type: str,
                         atr: float | None) -> ExitSignal | None:
        """INITIAL → (1차 목표 도달: 분할 익절 + 본절 고정) → TRAILING (ATR 연동 트레일링)."""
        r = self.r
        if p.stage == "TRAILING":
            offset = max(p.peak_price * r.trailing_min_drop_pct, (atr or 0.0) * r.trailing_atr_multiplier)
            trail = float(round_to_tick(p.peak_price - offset, "down", sec_type))
            if trail > p.stop_price:
                p.stop_price = trail
            if price <= p.stop_price:
                return ExitSignal(p.symbol, ExitReason.TRAILING_STOP, p.qty,
                                  f"{fmt_px(p.symbol, price)} ≤ 트레일 {fmt_px(p.symbol, p.stop_price)}")
            return None
        # INITIAL
        if p.stop_price and price <= p.stop_price:
            return ExitSignal(p.symbol, ExitReason.STOP_LOSS, p.qty,
                              f"{fmt_px(p.symbol, price)} ≤ 손절 {fmt_px(p.symbol, p.stop_price)}")
        risk_r = p.avg_price - p.initial_stop if p.initial_stop else 0.0
        target = p.avg_price + r.first_tp_r * risk_r if (r.first_tp_r > 0 and risk_r > 0) \
            else p.avg_price * (1 + r.first_tp_pct)
        if price >= target and not p.partial_taken:
            p.partial_taken = True            # 체결 전 중복 트리거 방지 (is_partial_tp_pending 역할)
            p.stage = "TRAILING"
            p.trail_active = True
            be = self.breakeven_price(p, sec_type)
            if be > p.stop_price:
                p.stop_price = be
            p.breakeven_set = True
            q = math.floor(p.qty * r.first_tp_sell_ratio)
            if p.qty >= 2 and r.first_tp_sell_ratio > 0 and 1 <= q < p.qty:
                return ExitSignal(p.symbol, ExitReason.TAKE_PROFIT, q, "1차 목표 도달: 분할 익절, 잔량 본절 고정")
            return None                        # 1주면 분할 없이 본절 고정 + 트레일링
        held_s = (now - p.entry_time).total_seconds()
        peak_pnl = p.peak_price / p.avg_price - 1 if p.avg_price else 0.0
        if held_s >= r.initial_time_cut_sec and peak_pnl < r.time_cut_peak_progress:
            return ExitSignal(p.symbol, ExitReason.TIME_CUT, p.qty,
                              f"{held_s/60:.1f}분 동안 최고 {peak_pnl*100:+.2f}%")
        return None

    def evaluate(self, p: Position, price: float, now: datetime, sec_type: str = "STOCK",
                 atr: float | None = None) -> ExitSignal | None:
        r = self.r
        if p.qty <= 0 or p.exiting:
            return None
        if p.symbol in self.hold_symbols:
            return self._evaluate_hold(p, price, sec_type, atr)
        if r.exit_mode == "staged":
            p.last_price = price
            if price > p.peak_price:
                p.peak_price = price
            return self._evaluate_staged(p, price, now, sec_type, atr)
        p.last_price = price
        if price > p.peak_price:
            p.peak_price = price
        pnl = p.pnl_pct(price)
        peak_pnl = p.peak_price / p.avg_price - 1 if p.avg_price else 0

        # 본전 스톱
        if not p.breakeven_set and peak_pnl >= r.breakeven_after_pct:
            be = round_to_tick(p.avg_price * (1 + self.pf.roundtrip_cost_pct(p.symbol)), "up", sec_type)
            if be > p.stop_price:
                p.stop_price = float(be)
            p.breakeven_set = True
        # 트레일링
        if not p.trail_active and peak_pnl >= r.trail_activate_pct:
            p.trail_active = True
        if p.trail_active:
            trail = round_to_tick(p.peak_price * (1 - r.trail_pct), "down", sec_type)
            if trail > p.stop_price:
                p.stop_price = float(trail)

        if p.stop_price and price <= p.stop_price:
            reason = ExitReason.TRAILING_STOP if (p.trail_active or p.breakeven_set) and \
                p.stop_price > p.initial_stop else ExitReason.STOP_LOSS
            return ExitSignal(p.symbol, reason, p.qty, f"{fmt_px(p.symbol, price)} ≤ 스톱 {fmt_px(p.symbol, p.stop_price)}")

        # 목표 수익 도달
        if pnl >= r.take_profit_pct and not p.partial_taken:
            p.partial_taken = True
            p.trail_active = True
            if r.partial_take_ratio > 0:
                q = math.floor(p.qty * r.partial_take_ratio)
                if q >= 1 and q < p.qty:
                    return ExitSignal(p.symbol, ExitReason.TAKE_PROFIT, q, f"목표 {r.take_profit_pct*100:.1f}% 도달 부분익절")
                if r.partial_take_ratio >= 1:
                    return ExitSignal(p.symbol, ExitReason.TAKE_PROFIT, p.qty, "목표 도달 전량익절")

        # 타임컷
        held_min = (now - p.entry_time).total_seconds() / 60
        if held_min >= r.time_cut_min and not p.trail_active and pnl < r.time_cut_min_progress:
            return ExitSignal(p.symbol, ExitReason.TIME_CUT, p.qty, f"{held_min:.1f}분 경과, 수익 {pnl*100:+.2f}%")
        return None

    # ------------------------------------------------------------------ 상태 저장
    def to_state(self) -> dict:
        return {"kill": self.kill.__dict__, "entries": self.entries_today,
                "paused_until": self.paused_until.isoformat() if self.paused_until else None,
                "pause_reason": self.pause_reason}

    def load_state(self, st: dict | None) -> None:
        if not st:
            return
        k = st.get("kill") or {}
        self.kill = KillState(bool(k.get("active")), k.get("reason", ""), k.get("at", ""), float(k.get("pnl_at_trigger", 0)))
        self.entries_today = {s: int(n) for s, n in (st.get("entries") or {}).items()}
        if st.get("paused_until"):
            try:
                self.paused_until = datetime.fromisoformat(st["paused_until"])
                self.pause_reason = st.get("pause_reason", "")
            except ValueError:
                pass

    def to_dict(self) -> dict:
        lim = self.loss_limit_krw()
        pnl = self.pf.daily_pnl()
        return {
            "capital": self.capital, "loss_limit": lim, "loss_limit_pct": -abs(self.r.daily_loss_limit),
            "pnl": pnl, "pnl_pct": pnl / self.capital if self.capital else 0,
            "realized": self.pf.realized_today, "unrealized": self.pf.unrealized_net(),
            "kill": self.kill.__dict__, "safe_mode": self.safe_mode, "manual_pause": self.manual_pause,
            "capital_set": float(self.r.capital), "avail_capital": self.avail_capital,
            "capital_max": bool(getattr(self.r, "capital_max", False)),
            "auto_hold": self.auto_hold, "armed": self.armed,
            "paused": bool(self.paused_until and self.clock.now() < self.paused_until),
            "pause_reason": self.pause_reason,
            "positions": len(self.pf.positions), "max_positions": self.r.max_positions,
        }
