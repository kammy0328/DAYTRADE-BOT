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

    MISS_KO = {"cost": "변동폭 작음", "extension": "VWAP 과열", "breakout": "고점 돌파 실패", "vwap": "VWAP 아래",
               "volume": "거래량 부족", "bullish": "양봉 아님"}

    def _cost_floor(self, symbol: str) -> float:
        r = self.s.risk
        return (r.commission_rate * 2 + r.tax_rate(symbol)) * self.p.min_atr_cost_mult

    def on_bar_close(self, symbol: str, bar: Candle, series: SymbolSeries, now: datetime) -> EntrySignal | None:
        p = self.p
        self.last_miss = None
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
        floor = self._cost_floor(symbol) if p.min_atr_cost_mult > 0 else 0.0
        cost_ok = not floor or bool(atr and atr / bar.close >= floor)
        extension = bar.close / vwap - 1.0
        ext_ok = extension <= p.max_vwap_extension
        vol_x = bar.volume / avg_vol if avg_vol > 0 else 0.0
        vol_ok = avg_vol > 0 and bar.volume >= avg_vol * p.vol_mult
        bullish = body > 0 and (rng == 0 or body / rng >= p.min_body_ratio)

        if p.mode in ("breakout", "both"):
            hh = max(b.high for b in prior)
            conds = {"cost": cost_ok, "extension": ext_ok, "breakout": bar.close > hh, "vwap": bar.close > vwap,
                     "volume": vol_ok, "bullish": bullish}
            if all(conds.values()):
                score = vol_x + max(0.0, 0.02 - extension) * 50
                return EntrySignal(symbol, bar.close, swing_low, f"{n}봉 고점 돌파·거래량 {vol_x:.1f}배", score, atr)
            missing = [k for k, v in conds.items() if not v]
            if len(missing) == 1:                     # 아깝게 놓친 봉: 일지에 남겨 조건이 너무 빡빡한지 나중에 판단
                self.last_miss = {"miss": missing[0], "px": bar.close, "hh": hh, "vol_x": round(vol_x, 2),
                                  "atr_pct": round(atr / bar.close, 5) if atr else None, "floor": round(floor, 5),
                                  "ext": round(extension, 4)}
        if not (cost_ok and ext_ok):
            return None
        if p.mode in ("vwap_reclaim", "both"):
            prev = bars[-2]
            if prev.close < vwap <= bar.close and bullish and avg_vol > 0 and bar.volume >= avg_vol * 1.2:
                return EntrySignal(symbol, bar.close, min(swing_low, prev.low), "VWAP 회복", vol_x, atr)
        return None

    def waiting_for(self, symbol: str, series: SymbolSeries) -> str:
        p = self.p
        bars = list(series.bars1)
        px = series.last_price or (bars[-1].close if bars else 0)
        if not px or not series.vwap or len(bars) < p.breakout_lookback:
            return ""
        if p.min_atr_cost_mult > 0:
            atr, floor = series.atr(14), self._cost_floor(symbol)
            if atr and atr / px < floor:
                return f"변동폭 작음 {atr / px * 100:.2f}% < {floor * 100:.2f}%"
        ext = px / series.vwap - 1.0
        if ext > p.max_vwap_extension:
            return f"VWAP 과열 +{ext * 100:.1f}%"
        if px <= series.vwap:
            return ""
        hh = max(b.high for b in bars[-p.breakout_lookback:])
        return f"돌파 대기 · 고점 {hh:,.{0 if hh >= 1000 else 2}f}"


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
