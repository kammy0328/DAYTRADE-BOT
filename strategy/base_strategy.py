"""전략 인터페이스.

전략은 '진입 신호'만 만든다. 청산(손절·트레일링·익절·타임컷)은 RiskManager 가 모든 전략에 공통으로 적용한다.
라이브/페이퍼/백테스트가 같은 전략 객체를 사용한다.
"""
from __future__ import annotations

import abc
from datetime import datetime

from core.models import Candle, EntrySignal
from market_data.candle_builder import SymbolSeries


class BaseStrategy(abc.ABC):
    name = "base"

    def __init__(self, settings):
        self.s = settings
        self.p = settings.strategy

    @abc.abstractmethod
    def on_bar_close(self, symbol: str, bar: Candle, series: SymbolSeries, now: datetime) -> EntrySignal | None:
        """1분봉 확정 시 호출. 진입 조건 충족 시 EntrySignal 반환."""

    def on_tick(self, symbol: str, price: float, series: SymbolSeries, now: datetime) -> EntrySignal | None:
        """선택: 틱 단위 트리거 (기본 미사용)."""
        return None
