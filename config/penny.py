"""동전주 탭 (국내·미국): 메인 단타 시장 기본값 위에 덮어쓰는 값과, 자동 판단이 겨룰 후보.

- 가격대를 메인 단타와 나눈다: 국내 메인 1,000원 이상 / 동전주 300~999원, 미국 메인 $3 이상 / 동전주 $0.50~$2.99.
  같은 종목을 두 쪽이 같이 잡는 일이 없게 하려는 것 (실거래로 올라가도 계좌 안에서 섞이지 않게).
- 동전주는 1호가가 가격의 0.1~0.3% (국내 300원이면 1원 = 0.33%) 라 비용이 크다. 그래서 손절·익절 폭을 넓게 두고,
  1분 변동폭이 왕복 비용의 2배를 넘는 종목만 본다. 어떤 설정이 맞는지는 PC 에서 리플레이로 매일 다시 겨룬다.
- 순위: 거래량(주식 수) 순위가 동전주를 가장 많이 담는다. 상승률·거래대금 순위를 더해 빠지는 종목을 줄인다.
"""
from __future__ import annotations

PENNY: dict[str, dict] = {
    "KR": {
        "scanner.min_price": 300, "scanner.max_price": 999,
        "scanner.min_trading_amount": 1_000_000_000,          # 당일 거래대금 10억 이상 (얇은 종목 제외)
        "scanner.ranking_kinds": ["MARKET_TRADING_VOLUME", "TOP_GAINERS", "MARKET_TRADING_AMOUNT"],
        "scanner.change_min": 0.03, "scanner.change_max": 0.20, "scanner.overheat_block": 0.25,
        "scanner.min_rvol": 3.0, "scanner.spike_block_pct": 0.07,
        "regime.inverse_symbols": [], "regime.bull_symbols": [],   # 인버스·지수 ETF 는 메인 단타만
        "strategy.max_vwap_extension": 0.03, "strategy.min_atr_cost_mult": 2.0, "strategy.max_entries_per_symbol": 1,
        "risk.stop_loss_pct": 0.02, "risk.min_stop_pct": 0.01, "risk.take_profit_pct": 0.04,
        "risk.trail_activate_pct": 0.02, "risk.trail_pct": 0.012, "risk.breakeven_after_pct": 0.015,
        "risk.time_cut_min": 6.0, "risk.time_cut_min_progress": 0.005,
        "risk.max_positions": 2, "risk.catastrophe_stop_pct": 0.06,
        "execution.max_spread_pct": 0.007,
    },
    "US": {
        "scanner.min_price": 0.5, "scanner.max_price": 2.99,
        "scanner.min_trading_amount": 3_000_000,              # 당일 거래대금 $3M 이상
        "scanner.ranking_kinds": ["TOP_GAINERS", "MARKET_TRADING_VOLUME", "MARKET_TRADING_AMOUNT"],
        "scanner.change_min": 0.08, "scanner.change_max": 1.00, "scanner.overheat_block": 2.0,
        "scanner.min_rvol": 3.0, "scanner.spike_block_pct": 0.10,
        "regime.inverse_symbols": [],
        "strategy.max_vwap_extension": 0.05, "strategy.min_atr_cost_mult": 2.0, "strategy.max_entries_per_symbol": 1,
        "risk.exit_mode": "staged", "risk.min_stop_atr": 1.0, "risk.first_tp_pct": 0.04,
        "risk.trailing_min_drop_pct": 0.015,
        "risk.stop_loss_pct": 0.03, "risk.min_stop_pct": 0.015, "risk.take_profit_pct": 0.06,
        "risk.max_positions": 2, "risk.catastrophe_stop_pct": 0.08,
        "execution.max_spread_pct": 0.012,
    },
}

LABEL = {"penny": "동전주"}
DEFAULT_PICK = {"penny": "pn_base"}


def lane_defaults(market: str, lane: str) -> dict:
    if lane == "penny":
        return PENNY[market.upper()]
    return {}


def apply_lane(s, lane: str) -> None:
    """설정에 탭 기본값을 덮어쓴다 (load_settings · 리플레이 make_settings 가 같은 순서로 부른다)."""
    s.lane = lane
    for key, value in lane_defaults(s.market, lane).items():
        sec, attr = key.split(".")
        setattr(getattr(s, sec), attr, list(value) if isinstance(value, list) else value)


def penny_candidates(market: str) -> dict[str, dict]:
    kr = market.upper() == "KR"
    out = {
        "pn_base": {},
        "pn_tight": {"risk.stop_loss_pct": 0.012, "risk.min_stop_pct": 0.008, "risk.take_profit_pct": 0.025,
                     "risk.trail_activate_pct": 0.012, "risk.trail_pct": 0.008, "risk.breakeven_after_pct": 0.01,
                     "risk.time_cut_min": 4.0, "risk.first_tp_pct": 0.025},
        "pn_wide": {"risk.stop_loss_pct": 0.035, "risk.min_stop_pct": 0.02, "risk.take_profit_pct": 0.07,
                    "risk.trail_activate_pct": 0.035, "risk.trail_pct": 0.018, "risk.breakeven_after_pct": 0.025,
                    "risk.time_cut_min": 10.0, "risk.first_tp_pct": 0.06, "risk.trailing_min_drop_pct": 0.02},
        "pn_pullback": {"strategy.name": "pullback"},
        "pn_morning": {"strategy.entry_window_end": "10:30" if kr else "11:00"},
        "pn_strong": {"scanner.change_min": 0.08 if kr else 0.20, "scanner.min_rvol": 5.0},
        "pn_hiband": {"scanner.min_price": 500 if kr else 1.0},
        "pn_cost3": {"strategy.min_atr_cost_mult": 3.0},
        "pn_vol2": {"strategy.vol_mult": 2.0},
    }
    if kr:
        out["pn_staged"] = {"risk.exit_mode": "staged", "risk.min_stop_atr": 1.0, "risk.first_tp_pct": 0.03,
                            "risk.trailing_min_drop_pct": 0.012}
    else:
        out["pn_classic"] = {"risk.exit_mode": "classic", "risk.min_stop_atr": 0.0}
    return out


PENNY_LABELS = {
    "pn_base": "동전주 돌파 (기본)",
    "pn_tight": "동전주 돌파 · 짧게 (손절 1.2% · 익절 2.5%)",
    "pn_wide": "동전주 돌파 · 넓게 (손절 3.5% · 익절 7%)",
    "pn_staged": "동전주 돌파 · 단계별 청산",
    "pn_classic": "동전주 돌파 · 단순 청산",
    "pn_pullback": "동전주 눌림 재돌파",
    "pn_morning": "동전주 돌파 · 오전만",
    "pn_strong": "동전주 돌파 · 강한 종목만 (거래량 5배)",
    "pn_hiband": "동전주 돌파 · 500원 / $1 이상만",
    "pn_cost3": "동전주 돌파 · 흔들림 큰 종목만",
    "pn_vol2": "동전주 돌파 · 거래량 조건 완화",
}
