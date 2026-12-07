"""단기 모멘텀 돌파 / VWAP 리클레임 전략.

breakout   : 확정 1분봉 종가가 직전 N봉 고점을 돌파 + 거래량 k배 + VWAP 위 + 양봉 몸통 + 과이격 아님
vwap_reclaim: 직전 봉이 VWAP 아래(눌림), 확정봉이 VWAP 위로 종가 회복 + 거래량 증가
손절 힌트 = 직전 스윙저점(최근 N봉 최저가)
"""
from __future__ import annotations

from datetime import datetime

from core.models import Candle, EntrySignal
from market_data.candle_builder import SymbolSeries
from strategy.base_strategy import BaseStrategy


class MomentumBreakout(BaseStrategy):
    name = "momentum_breakout"

    def on_bar_close(self, symbol: str, bar: Candle, series: SymbolSeries, now: datetime) -> EntrySignal | None:
        p = self.p
        bars = list(series.bars1)
        n = p.breakout_lookback
        if len(bars) < n + 1:
            return None
        prior = bars[-n - 1:-1]
        vwap = series.vwap
        if vwap <= 0:
            return None
        rng = bar.high - bar.low
        body = bar.close - bar.open
        avg_vol = sum(b.volume for b in prior) / n if prior else 0
        swing_low = min(b.low for b in bars[-n:])
        atr = series.atr(14)
        # 비용 대비 변동성: 1분 평균 변동폭이 왕복 비용의 k배도 안 되면 수익 낼 여지가 없다
        if p.min_atr_cost_mult > 0:
            r = self.s.risk
            rt_cost = r.commission_rate * 2 + r.tax_rate(symbol)
            if not atr or atr / bar.close < rt_cost * p.min_atr_cost_mult:
                return None
        extension = bar.close / vwap - 1.0
        if extension > p.max_vwap_extension:
            return None
        vol_ok = avg_vol > 0 and bar.volume >= avg_vol * p.vol_mult
        bullish = body > 0 and (rng == 0 or body / rng >= p.min_body_ratio)

        if p.mode in ("breakout", "both"):
            hh = max(b.high for b in prior)
            if bar.close > hh and bar.close > vwap and vol_ok and bullish:
                score = (bar.volume / avg_vol) + max(0.0, 0.02 - extension) * 50
                return EntrySignal(symbol, bar.close, swing_low, f"{n}봉 고점 돌파·거래량 {bar.volume/avg_vol:.1f}배",
                                   score, atr)
        if p.mode in ("vwap_reclaim", "both"):
            prev = bars[-2]
            if prev.close < vwap <= bar.close and bullish and avg_vol > 0 and bar.volume >= avg_vol * 1.2:
                score = bar.volume / avg_vol
                return EntrySignal(symbol, bar.close, min(swing_low, prev.low), "VWAP 회복", score, atr)
        return None


def make_strategy(settings) -> BaseStrategy:
    name = settings.strategy.name
    if name == "momentum_breakout":
        return MomentumBreakout(settings)
    if name == "pullback":
        from strategy.pullback import PullbackRebreak
        return PullbackRebreak(settings)
    if name == "orb":
        from strategy.orb import OpeningRangeBreakout
        return OpeningRangeBreakout(settings)
    raise ValueError(f"알 수 없는 전략: {name}")
