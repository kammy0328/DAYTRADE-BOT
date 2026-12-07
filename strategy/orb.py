"""시초 구간 돌파 (Opening Range Breakout, 롱 전용).

근거: Zarattini & Aziz (2023), "Can Day Trading Really Be Profitable?" — 거래량이 몰린 종목(stocks in play)의
첫 5분 구간이 양봉이면 그 고가 돌파 시 진입, 손절은 일봉 ATR 의 10%, 청산은 장 마감. 승률은 낮지만
이긴 거래를 장 마감까지 끌고 가서 손익비로 버는 구조라 거래 횟수가 적다(비용 부담이 작다).

이 구현
- 장 시작 후 orb_minutes 분의 1분봉으로 시초 구간 고가/저가 계산 (늦게 편입된 종목도 시드된 봉으로 계산)
- 구간이 양봉(마지막 종가 > 첫 시가)일 때만 무장(armed)
- 틱이 구간 고가를 넘는 순간 진입 신호 (종목당 하루 1회)
- 손절/청산은 RiskManager: stop_mode="orb", 트레일링·타임컷은 프리셋에서 끈다
"""
from __future__ import annotations

from datetime import datetime, timedelta

from core.models import Candle, EntrySignal
from market_data.candle_builder import SymbolSeries
from strategy.base_strategy import BaseStrategy


class OpeningRangeBreakout(BaseStrategy):
    name = "orb"
    tick_driven = True   # 엔진이 틱마다 on_tick 을 호출

    def _open_dt(self, now: datetime) -> datetime:
        h, m = (int(x) for x in self.s.profile.open_hm.split(":"))
        return now.replace(hour=h, minute=m, second=0, microsecond=0)

    def _evaluate_range(self, series: SymbolSeries, now: datetime) -> None:
        if series.or_state:
            return
        o = self._open_dt(now)
        end = o + timedelta(minutes=self.p.orb_minutes)
        if now < end:
            return
        bars = [b for b in series.bars1 if o <= b.start < end]
        if len(bars) < max(2, self.p.orb_minutes - 1):
            series.or_state = "skip"          # 시초 구간 데이터가 부족하면 그날은 쉰다
            return
        series.or_high = max(b.high for b in bars)
        series.or_low = min(b.low for b in bars)
        series.or_state = "armed" if bars[-1].close > bars[0].open else "skip"

    def on_bar_close(self, symbol: str, bar: Candle, series: SymbolSeries, now: datetime) -> EntrySignal | None:
        self._evaluate_range(series, now)
        return None

    def on_tick(self, symbol: str, price: float, series: SymbolSeries, now: datetime) -> EntrySignal | None:
        if not series.or_state:
            self._evaluate_range(series, now)
        if series.or_state != "armed" or series.or_high is None or price <= series.or_high:
            return None
        series.or_state = "done"
        return EntrySignal(symbol, price, stop_hint=series.or_low, reason="시초 구간 고가 돌파",
                           score=1.0, atr=series.daily_atr)


# ORB 를 쓸 때 함께 적용하는 청산 설정: 장 마감까지 보유, 손절만
ORB_RISK_PRESET = {
    "risk.stop_mode": "orb", "risk.take_profit_pct": 9.99, "risk.trail_activate_pct": 9.99,
    "risk.breakeven_after_pct": 9.99, "risk.time_cut_min": 9999.0, "risk.min_stop_pct": 0.003,
    "strategy.max_entries_per_symbol": 1,
}
