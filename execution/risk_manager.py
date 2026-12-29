"""리스크 관리: 킬 스위치, 진입 가능 여부, 포지션 사이징, 손절/트레일링/익절/타임컷.

순수 로직(동기)으로 작성해 단위 테스트가 쉽다. 주문 실행은 OrderManager 가 맡는다.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Callable

from core.clock import Phase
from core.live_lock import REASON as LOCK_REASON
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



def capital_tier(capital: float, unit: float, base_pos: int, base_weight: float, base_risk: float, base_cap: float) -> dict:
    """자금 구간 (원 기준, unit 으로 통화 환산).
      50만원 미만     : 1종목 · 95% · 위험 1.5%   (1주라도 살 수 있게 한 종목에 집중)
      50만~300만원    : 2종목 · 48% · 위험 0.8%
      300만~3,000만원 : 기본값 (2종목 · 40% · 0.5%)  ← 백테스트 기준
      3,000만~1억원   : 3종목 · 30% · 0.4%
      1억원 이상      : 4종목 · 22% · 0.3%
    종목당 최대 투입금은 자금이 커지면 같이 늘리되 2,000만원에서 멈춘다 (호가가 얇은 종목에서 밀리지 않게)."""
    c = capital / unit if unit else capital
    if c < 500_000:
        name, pos, w, risk = "소액", 1, 0.95, 0.015
    elif c < 3_000_000:
        name, pos, w, risk = "소액", 2, 0.48, 0.008
    elif c < 30_000_000:
        name, pos, w, risk = "기본", base_pos, base_weight, base_risk
    elif c < 100_000_000:
        name, pos, w, risk = "대형", 3, 0.30, 0.004
    else:
        name, pos, w, risk = "대형", 4, 0.22, 0.003
    cap = base_cap if c < 30_000_000 else min(max(base_cap, capital * w), 20_000_000 * unit)
    return {"name": name, "max_positions": pos, "weight": w, "risk": risk, "max_order": cap}

PAPER_SLOW_DAYS = 10       # 페이퍼 성적을 보는 거래일 수
PAPER_SLOW_MIN_DAYS = 5    # 이보다 적으면 페이퍼로는 판단하지 않는다
PAPER_SLOW_MULT = 2.0      # 실전 기준(5일 -1.5%)의 두 배 기간·두 배 손실 (10일 -3%)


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
        self.live_lock: Callable[[], bool] | None = None   # 실거래 잠금 (엔진이 실거래일 때만 연결, core/live_lock.py)
        self.armed = True            # live 는 UI 에서 '실거래 시작'을 눌러야 True
        self.capital_override: float | None = None
        self.size_factor = 1.0       # 실전 성적 감속 (1.0 = 평소, 0.5 = 절반 수량)
        self.slow_reason = ""

    def update_performance(self, recent_net: float, days: int, paper_ret: float | None = None, paper_days: int = 0) -> bool:
        """최근 실현 손익으로 감속 여부를 정한다. 상태가 바뀌면 True.
        페이퍼(같은 전략, 같은 시세)가 최근 10거래일 운용 금액의 -3% 이하면 실거래도 줄인다 (표본이 더 많은 쪽의 경고)."""
        r = self.r
        slow = r.perf_slow_pct > 0 and days > 0 and recent_net <= -r.perf_slow_pct * self.capital
        pslow = (not slow and r.perf_slow_pct > 0 and paper_ret is not None and paper_days >= PAPER_SLOW_MIN_DAYS
                 and paper_ret <= -PAPER_SLOW_MULT * r.perf_slow_pct)
        f = r.perf_slow_factor if (slow or pslow) else 1.0
        changed = f != self.size_factor or bool(pslow) != bool(getattr(self, "_paper_slow", False))
        self.size_factor = f
        self._paper_slow = bool(pslow)
        if slow:
            self.slow_reason = (f"최근 {days}거래일 실전 손익 {fmt_money(self.s.market, recent_net, signed=True)} "
                                f"→ 매수 수량을 절반으로 줄였습니다 (회복되면 자동 복귀)")
        elif pslow:
            self.slow_reason = (f"페이퍼 최근 {paper_days}거래일 {paper_ret * 100:+.1f}% (같은 전략) "
                                f"→ 실거래 매수 수량을 절반으로 줄였습니다 (페이퍼가 회복되면 자동 복귀)")
        else:
            self.slow_reason = ""
        return changed

    # ------------------------------------------------------------------ 기준 자본
    @property
    def capital(self) -> float:
        return self.capital_override or float(self.r.capital)

    def loss_limit_krw(self) -> float:
        return -abs(self.r.daily_loss_limit) * self.capital

    # ------------------------------------------------------------------ 자금 규모별 자동 조정
    def tier(self) -> dict:
        """운용 금액 → 보유 종목 수 · 종목당 비중 · 1회 위험 · 종목당 최대 투입금.
        백테스트로 검증한 기준(300만~3,000만원: 2종목·40%·0.5%)은 그대로 두고, 그보다 적거나 많을 때만 바꾼다."""
        r = self.r
        if not getattr(r, "auto_scale", True):
            return {"name": "수동", "max_positions": r.max_positions, "weight": r.max_weight,
                    "risk": r.risk_per_trade, "max_order": r.max_order_krw}
        unit = 1.0 if self.s.market == "KR" else 1.0 / 1400.0          # 미국은 달러 (1달러 ≈ 1,400원으로 구간만 나눔)
        return capital_tier(self.capital, unit, r.max_positions, r.max_weight, r.risk_per_trade, r.max_order_krw)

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

    def locked(self) -> bool:
        return self.live_lock is not None and bool(self.live_lock())

    def entry_block(self, symbol: str, phase: Phase, has_active_order: bool, skip_hold: bool = False) -> str:
        """새로 사지 못하는 까닭 ('' 이면 살 수 있음). skip_hold: 실거래 잠금·관망은 빼고 본다 (신호 자체에 다른 막힘이 있는지 먼저
        알아볼 때만. 이것으로 매수를 허용하지 않는다 → 호출한 쪽이 끝에 skip_hold 없이 다시 확인)."""
        now = self.clock.now()
        if self.locked() and not skip_hold:
            return LOCK_REASON
        if not self.armed:
            return "실거래 대기"
        if self.kill.active:
            return "킬 스위치"
        if self.manual_pause:
            return "정지됨 (사용자)"
        if self.auto_hold and not skip_hold:
            return self.auto_hold
        if self.avail_capital is not None and self.avail_capital <= 0:
            return "토스 주문가능금액 없음"
        if self.safe_mode:
            return f"안전 모드: {self.safe_mode}"
        if self.paused_until and now < self.paused_until:
            return self.pause_reason
        if phase != Phase.TRADING:
            return f"진입 불가 시간 ({phase.label})"
        for w in self._windows(now, "block"):            # 경제 일정 (예: FOMC 발표 30분 전부터, 발표 직후 30분)
            return w["reason"]
        if self.r.daily_profit_lock_pct > 0 and self.pf.daily_pnl() >= self.r.daily_profit_lock_pct * self.capital:
            return "당일 목표 수익 달성 (신규 진입 중단)"
        if symbol in self.pf.positions:
            return "이미 보유"
        if has_active_order:
            return "진행 중 주문"
        maxpos = self.tier()["max_positions"]
        if len(self.pf.positions) >= maxpos:
            return f"최대 보유 {maxpos}종목"
        lim = self.s.regime.inverse_max_entries if symbol in self.hold_symbols else self.s.strategy.max_entries_per_symbol
        if self.entries_today.get(symbol, 0) >= lim:
            return f"당일 진입 {lim}회 소진"
        return ""

    # ------------------------------------------------------------------ 경제 일정 규칙 (엔진이 날마다 정함)
    # event_rules: [{"kind": "half"|"block", "tz", "start": time|None, "end": time|None, "reason"}]
    def _windows(self, now, kind: str) -> list[dict]:
        out = []
        for w in getattr(self, "event_rules", None) or []:
            if w["kind"] != kind:
                continue
            t = now.astimezone(w["tz"]).time().replace(tzinfo=None)
            if (w["start"] is None or t >= w["start"]) and (w["end"] is None or t < w["end"]):
                out.append(w)
        return out

    def event_factor_now(self) -> float:
        return 0.5 if self._windows(self.clock.now(), "half") else 1.0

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

    def size(self, price: float, stop: float, buying_power: float, weight: float | None = None,
             risk: float | None = None) -> int:
        if price <= 0:
            return 0
        r = self.r
        t = self.tier()
        if weight:                                   # 인버스처럼 따로 정한 비중
            t = {**t, "weight": float(weight)}
        if risk:                                     # 인버스처럼 따로 정한 1회 손실 한도
            t = {**t, "risk": float(risk)}
        caps = {"종목당 비중": self.capital * t["weight"], "1회 주문 한도": t["max_order"], "주문가능 현금": buying_power * 0.98}
        limit_by = min(caps, key=caps.get)
        budget = caps[limit_by]
        unit = price * (1 + r.commission_rate)
        qty = math.floor(budget / unit)
        why = f"{limit_by} {budget:,.0f} < 1주 {unit:,.0f}" if qty < 1 else ""
        if t["risk"] > 0 and stop and price > stop:
            risk_qty = math.floor(self.capital * t["risk"] / (price - stop))
            if risk_qty < 1 and qty >= 1:
                why = (f"손절폭이 넓음: 1주 손실 {price - stop:,.2f} > 거래당 허용 손실 {self.capital * t['risk']:,.0f}"
                       f" (운용 금액의 {t['risk'] * 100:.2f}%)")
            qty = min(qty, risk_qty)
        f = (self.size_factor * self.event_factor_now() * getattr(self, "vol_factor", 1.0)
             * getattr(self, "guard_factor", 1.0))      # 실거래 안전장치 (실제가 리플레이를 못 따라가면 절반)
        if f < 1.0 and qty > 1:
            qty = max(1, math.floor(qty * f))
        self.last_size_why = why if qty < 1 else ""      # '진입 수량 0' 이유 (화면·로그)
        return max(0, qty)

    def max_affordable_price(self) -> float:
        """한 종목에 넣을 수 있는 최대 금액 = 살 수 있는 1주 가격의 상한 (이보다 비싼 종목은 감시해도 못 산다)."""
        t = self.tier()
        return min(self.capital * t["weight"], t["max_order"]) / (1 + self.r.commission_rate)

    def on_entry_filled(self, symbol: str) -> None:
        self.entries_today[symbol] = self.entries_today.get(symbol, 0) + 1

    # ------------------------------------------------------------------ 포지션 관리 (틱마다)
    def breakeven_price(self, p: Position, sec_type: str = "STOCK") -> float:
        buf = self.r.breakeven_buffer_pct or (self.pf.roundtrip_cost_pct(p.symbol) + 0.0002)
        return float(round_to_tick(p.avg_price * (1 + buf), "up", sec_type))

    def _evaluate_hold(self, p: Position, price: float, sec_type: str, atr: float | None,
                       now: datetime | None = None) -> ExitSignal | None:
        """하락장 인버스 보유: 부분익절 없이 고점에서 ATR×k 아래로 따라 올라가는 스톱.
        inverse_max_hold_min 을 정하면 그 시간 넘게 본전 근처(±band)일 때 정리 (잠금 해제·장 마감 정리는 엔진이 따로 함)"""
        p.last_price = price
        g = self.s.regime
        mx = int(getattr(g, "inverse_max_hold_min", 0) or 0)
        if (mx > 0 and now is not None and p.symbol in (g.inverse_symbols or []) and p.avg_price
                and (now - p.entry_time).total_seconds() >= mx * 60
                and abs(price / p.avg_price - 1) < float(getattr(g, "inverse_flat_band", 0.003) or 0.0)):
            return ExitSignal(p.symbol, ExitReason.TIME_CUT, p.qty,
                              f"인버스 {mx}분 보유했지만 본전 근처 ({(price / p.avg_price - 1) * 100:+.2f}%) → 정리")
        if price > p.peak_price:
            p.peak_price = price
        k = self.s.regime.bull_trail_atr if p.symbol in (self.s.regime.bull_symbols or []) else self.s.regime.inverse_trail_atr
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
            return self._evaluate_hold(p, price, sec_type, atr, now)
        mh = int(getattr(r, "max_hold_min", 0) or 0)
        if mh > 0 and p.entry_time is not None and (now - p.entry_time).total_seconds() >= mh * 60:
            p.last_price = price               # 최대 보유 시간 (조합 탐색 후보): 오래 끌면 손익과 상관없이 정리
            return ExitSignal(p.symbol, ExitReason.TIME_CUT, p.qty,
                              f"최대 보유 {mh}분 경과 ({p.pnl_pct(price) * 100:+.2f}%)")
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
            "auto_hold": self.auto_hold, "armed": self.armed, "live_lock": self.locked(),
            "paused": bool(self.paused_until and self.clock.now() < self.paused_until),
            "pause_reason": self.pause_reason,
            "positions": len(self.pf.positions), "max_positions": self.tier()["max_positions"],
            "tier": self.tier(), "size_factor": self.size_factor, "slow_reason": self.slow_reason,
            "event_factor": self.event_factor_now(), "event_reason": getattr(self, "event_reason", ""),
            "vol_factor": getattr(self, "vol_factor", 1.0), "vol_reason": getattr(self, "vol_reason", ""),
        }
