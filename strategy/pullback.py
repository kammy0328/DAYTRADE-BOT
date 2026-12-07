"""A급 타점: 1차 돌파 → 눌림 → 눌림 고점 재돌파 (보강지시서 3.1).

상태(종목별)
  IDLE      기준 고점(시초 5분 고가 또는 직전 N봉 최고가)을 VWAP 위에서 종가 돌파하면 → BROKE
  BROKE     돌파 후 고점(peak) 추적. 음봉/하락 마감이 나오면 눌림 시작 → PULLBACK
  PULLBACK  눌림 저점이 고점 대비 max_pullback_pct 이상 깊어지면 폐기(IDLE).
            저점이 VWAP 또는 EMA9 근처(pullback_touch_pct)까지 왔고, 이후 확정봉이
            직전 봉 고가(눌림 고점)를 양봉·거래량 급증·종가 상단 마감으로 넘으면 → 진입 신호
  1차 돌파 후 pattern_timeout_min 분이 지나도 재돌파가 없으면 폐기.

공통 확인(컨플루언스): 종가 > VWAP, EMA9 > EMA20(옵션), 허용 시간대, 체결강도 근사(실시간 틱이 있을 때)
손절 힌트 = 눌림 저점 (RiskManager 가 -1.2% 상한과 최소 손절폭으로 보정)
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta

from core.models import Candle, EntrySignal
from market_data.candle_builder import SymbolSeries
from strategy.base_strategy import BaseStrategy


@dataclass
class _P:
    state: str = "IDLE"
    t_break: datetime | None = None
    peak: float = 0.0
    pb_high: float = 0.0
    pb_low: float = 0.0
    touched: bool = False
    break_vol: float = 0.0


def in_windows(now: datetime, windows: list) -> bool:
    if not windows:
        return True
    m = now.hour * 60 + now.minute
    for a, b in windows:
        ah, am = (int(x) for x in a.split(":"))
        bh, bm = (int(x) for x in b.split(":"))
        if ah * 60 + am <= m < bh * 60 + bm:
            return True
    return False


class PullbackRebreak(BaseStrategy):
    name = "pullback"

    def __init__(self, settings):
        super().__init__(settings)
        self.st: dict[str, _P] = {}

    def _open_dt(self, now: datetime) -> datetime:
        h, m = (int(x) for x in self.s.profile.open_hm.split(":"))
        return now.replace(hour=h, minute=m, second=0, microsecond=0)

    def _ref_high(self, series: SymbolSeries, bars: list[Candle], now: datetime) -> float:
        o = self._open_dt(now)
        orb = [b for b in bars if o <= b.start < o + timedelta(minutes=5)]
        prior = bars[-self.p.ref_high_lookback - 1:-1]
        cands = []
        if orb and bars[-1].start >= o + timedelta(minutes=5):
            cands.append(max(b.high for b in orb))
        if len(prior) >= 5:
            cands.append(max(b.high for b in prior))
        return min(cands) if cands else 0.0

    def on_bar_close(self, symbol: str, bar: Candle, series: SymbolSeries, now: datetime) -> EntrySignal | None:
        p = self.p
        bars = list(series.bars1)
        if len(bars) < 6:
            return None
        vwap = series.vwap
        st = self.st.setdefault(symbol, _P())
        if st.state != "IDLE" and st.t_break and now - st.t_break > timedelta(minutes=p.pattern_timeout_min):
            self.st[symbol] = st = _P()

        if st.state == "IDLE":
            ref = self._ref_high(series, bars, now)
            if ref and bar.close > ref and bar.close > vwap:
                st.state, st.t_break, st.peak, st.break_vol = "BROKE", now, bar.high, bar.volume
            return None

        if st.state == "BROKE":
            if bar.close >= bar.open and bar.high >= st.peak:
                st.peak = max(st.peak, bar.high)        # 돌파 연장
                return None
            st.state, st.pb_high, st.pb_low = "PULLBACK", bar.high, bar.low
            st.touched = self._touch(bar.low, vwap, series.ema9)
            return None

        # PULLBACK
        if bar.low < st.pb_low:
            st.pb_low = bar.low
        if st.peak and st.pb_low < st.peak * (1 - p.max_pullback_pct):
            self.st[symbol] = _P()                      # 너무 깊음 → 폐기
            return None
        st.touched = st.touched or self._touch(bar.low, vwap, series.ema9)
        # 직전 눌림 고점 = 바로 앞 봉(눌림 구간의 마지막 봉) 고가. 이걸 양봉 종가로 넘으면 재돌파
        prev_high = bars[-2].high
        trigger = bar.close > prev_high and bar.close > bar.open
        if not trigger:
            return None
        # 재돌파 후보 — 컨플루언스 확인
        prior5 = bars[-6:-1]
        avg5 = sum(b.volume for b in prior5) / 5
        ok = (st.touched and bar.close > vwap and avg5 > 0 and bar.volume >= avg5 * p.volume_spike_ratio
              and bar.close_location >= p.min_close_location
              and in_windows(now, p.trading_windows))
        if ok and p.require_ema_trend and series.ema9 is not None and series.ema20 is not None:
            ok = series.ema9 > series.ema20
        if ok and p.min_trade_strength > 0 and bar.strength is not None:
            ok = bar.strength >= p.min_trade_strength
        if ok and bar.close / vwap - 1 > p.max_vwap_extension:
            ok = False
        self.st[symbol] = _P()                          # 신호 여부와 관계없이 패턴 종료
        if not ok:
            return None
        return EntrySignal(symbol, bar.close, stop_hint=st.pb_low, reason="돌파 후 눌림 재돌파",
                           score=bar.volume / avg5, atr=series.atr(14))

    def _touch(self, low: float, vwap: float, ema9: float | None) -> bool:
        t = self.p.pullback_touch_pct
        levels = [x for x in (vwap, ema9) if x]
        return any(low <= lv * (1 + t) for lv in levels)


def pullback_preset(market: str = "KR") -> dict:
    """보강지시서 기본값 + 검토·검증 반영.

    2026-11-09~12-04 리플레이(국내 20일·미국 19일) 결과 반영:
    - 4분 타임컷은 두 시장 모두 성적을 깎았다 (국내 -1.12% → 타임컷 없이 +0.70%) → 끔
    - 1차 목표는 고정 +1.5% 대신 1.5R, 분할 익절은 30% (국내 최고 +1.36%, 미국 +0.86%)
    - 오후 창 단축, 최소 손절폭(0.5% 또는 1분 ATR)
    """
    windows = [["09:05", "10:15"], ["14:20", "14:50"]] if market == "KR" else [["09:35", "10:45"], ["14:30", "15:20"]]
    return {
        "strategy.trading_windows": windows, "strategy.max_turnover_rank": 10,
        "risk.exit_mode": "staged", "risk.stop_mode": "fixed_or_swing", "risk.stop_loss_pct": 0.012,
        "risk.min_stop_pct": 0.005, "risk.min_stop_atr": 1.0,
        "risk.first_tp_r": 1.5, "risk.first_tp_sell_ratio": 0.3, "risk.initial_time_cut_sec": 99999.0,
    }
