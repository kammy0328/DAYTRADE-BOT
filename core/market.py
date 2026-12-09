"""시장별 프로필 (국내 KR / 미국 US).

시간표는 '그 시장의 현지 시각' 기준이다. 엔진의 시계도 시장 현지 시간대로 돈다.
- KR: Asia/Seoul, 09:00~15:30, 종가 단일가 15:20
- US: America/New_York, 09:30~16:00 (서머타임은 zoneinfo 가 자동 처리 → KST 22:30/23:30 개장)
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import tzinfo

from core.tz import get_tz


@dataclass(frozen=True)
class MarketProfile:
    code: str
    label: str
    tz: tzinfo
    currency: str
    decimals: int
    ws_topic: str
    open_hm: str
    defaults: dict = field(default_factory=dict)  # "section.key" -> value (설정 기본값 덮어쓰기)


KR = MarketProfile(
    code="KR", label="국내", tz=get_tz("Asia/Seoul"), currency="KRW", decimals=0, ws_topic="trade:kr",
    open_hm="09:00",
    defaults={
        # 2026-11-09~12-07 리플레이: 튜닝 구간 +0.71%, 미사용 검증 구간 +0.19% — 두 구간 모두 플러스였던 유일한 변경
        "strategy.max_vwap_extension": 0.015,
        # 2026-12 개선 그리드 (20거래일, 앞·뒤 10일 모두 개선): +0.91% → +2.06%, MDD 1.27% → 0.95%
        # 같은 종목 재진입 금지 + 1분 ATR 이 왕복비용의 2배 미만인 종목 제외
        "strategy.max_entries_per_symbol": 1,
        "strategy.min_atr_cost_mult": 2.0,
        # 2026-12 하락장 대응 (20거래일): 시장 필터가 15분 넘게 잠기면 KODEX 인버스(1배)를 사서 잠금 동안 보유,
        # 해제·장 마감·고점-4ATR 스톱에 정리. +2.06% → +7.43%, 앞·뒤 10일 모두 개선 (2배 인버스·미국은 효과 없음)
        "regime.inverse_symbols": ["114800"], "regime.inverse_mode": "hold",
        # 2026-12 전체 비교 (20거래일, 16가지): 신호봉 거래량 기준 3배 → 4배. +7.43% → +8.07%, 앞·뒤 10일 모두 개선,
        # 나아진 날 5일 / 나빠진 날 0일, 거래 69 → 63회, 승률 54 → 59%. (2배는 +2.96% 로 크게 나쁨. 미국은 차이 없어 3배 유지)
        "strategy.vol_mult": 4.0,
    },
)

US = MarketProfile(
    code="US", label="미국", tz=get_tz("America/New_York"), currency="USD", decimals=2, ws_topic="trade:us",
    open_hm="09:30",
    defaults={
        "schedule.preopen": "09:10", "schedule.market_open": "09:30", "schedule.no_entry_until": "09:35",
        "schedule.entry_cutoff": "15:40", "schedule.liquidation_start": "15:45",
        "schedule.liquidation_deadline": "15:55", "schedule.closing_auction": "16:00",
        "schedule.market_close": "16:00", "schedule.report_at": "16:05",
        "risk.capital": 7000, "risk.max_order_krw": 3500,
        "risk.commission_rate": 0.001, "risk.sell_tax_rate": 0.0000206,   # 토스 0.1% + SEC fee
        "scanner.min_price": 3, "scanner.min_trading_amount": 30_000_000, "scanner.overheat_block": 0.30,
        "regime.indices": ["SPY", "QQQ"],
        # 2026-12 개선 그리드 (19거래일, 앞·뒤 모두 개선): +1.13% → +2.16%, 승률 50% → 64%
        # 단계별 청산(본절 잠금·부분익절·ATR 트레일) + 손절폭 최소 1 ATR + 같은 종목 재진입 금지
        "risk.exit_mode": "staged", "risk.min_stop_atr": 1.0,
        "strategy.max_entries_per_symbol": 1,
        # 12-09 사용자 요청으로 SH 인버스를 켰지만 12-10 미국 32일 리플레이: 지금 전략 인버스 켬 -0.66% (거래 110회) vs
        # 끔 +3.27% (26회), 기본 전략도 +0.81% → -3.22%. 미국 하락 잠금은 짧게 자주 풀려 인버스가 왕복 수수료 0.2% 만
        # 반복해서 냈다 → 미국 기본은 다시 끔. 인버스 변형(-1% 넘게 내린 날만 +2.01% 등)은 후보로만 겨룬다
        "regime.inverse_symbols": [], "regime.inverse_mode": "hold",
    },
)

MARKETS = {"KR": KR, "US": US}


def fmt_px(symbol: str, v: float) -> str:
    """로그·알림용 가격 표기: 국내 12,340 / 미국 $123.45"""
    return f"{v:,.0f}" if is_kr_symbol(symbol) else f"${v:,.2f}"


def fmt_money(market: str, v: float, signed: bool = False) -> str:
    sign = "+" if signed and v > 0 else ("-" if v < 0 else "")
    a = abs(v)
    return f"{sign}{a:,.0f}원" if market == "KR" else f"{sign}${a:,.2f}"


def is_kr_symbol(symbol: str) -> bool:
    """KRX 종목코드는 숫자로 시작하는 6자리 (예: 005930, 0101N0). 그 외는 미국 티커."""
    return len(symbol) == 6 and symbol[0].isdigit()


def market_of(symbol: str) -> str:
    return "KR" if is_kr_symbol(symbol) else "US"


def sec_of(symbol: str, security_type: str = "STOCK") -> str:
    """호가단위 계산용 증권 유형. 미국 종목은 'US_' 접두."""
    if market_of(symbol) == "US":
        return security_type if security_type.startswith("US_") else f"US_{security_type}"
    return security_type
