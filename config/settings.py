"""중앙 설정.

우선순위: 기본값 < .env(환경변수) < data/user_settings.json (UI에서 저장한 값)
비밀정보(Client ID/Secret, 계좌, 텔레그램 토큰)는 .env 에서만 읽고 user_settings.json 에는 저장하지 않는다.
"""
from __future__ import annotations

import json
import logging
import os
from dataclasses import asdict, dataclass, field, fields
from datetime import time
from pathlib import Path

try:
    from dotenv import load_dotenv
except ImportError:  # pragma: no cover
    load_dotenv = None

import sys

ROOT = Path(__file__).resolve().parent.parent
# exe(PyInstaller)로 실행하면 .env 와 data 폴더는 exe 옆에 둔다
APP_DIR = Path(sys.executable).resolve().parent if getattr(sys, "frozen", False) else ROOT
# exe 로 실행하면 설정·키·기록은 프로그램 폴더가 아니라 사용자 폴더(%LOCALAPPDATA%\DaytradeBot)에 둔다.
# → 설치 파일로 업데이트하거나 exe 를 다른 곳으로 옮겨도 키와 기록이 그대로 남는다
if getattr(sys, "frozen", False):
    import os as _os
    USER_DIR = Path(_os.environ.get("LOCALAPPDATA") or Path.home()) / "DaytradeBot"
else:
    USER_DIR = ROOT
DATA_DIR = USER_DIR / "data"
ENV_PATH = USER_DIR / ".env"
USER_SETTINGS_PATH = DATA_DIR / "user_settings.json"


def _t(s: str) -> time:
    h, m = s.split(":")[:2]
    return time(int(h), int(m))


def _env(name: str, default=None, cast=str):
    v = os.getenv(name)
    if v is None or v == "":
        return default
    if cast is bool:
        return v.strip().lower() in ("1", "true", "yes", "y", "on")
    try:
        if cast is int:
            return int(float(v.strip().replace(",", "")))     # "75.0", "100,000" 도 받아들임
        if cast is float:
            return float(v.strip().replace(",", ""))
        return cast(v)
    except (TypeError, ValueError):
        # 설정 한 줄이 잘못돼도 프로그램이 안 켜지는 일은 없게: 기본값으로
        logging.getLogger("settings").warning("설정 %s=%r 을 읽지 못해 기본값을 씁니다", name, v)
        return default


@dataclass
class Secrets:
    client_id: str = ""
    client_secret: str = ""
    account_seq: str = ""  # X-Tossinvest-Account (accountSeq). 비우면 첫 번째 BROKERAGE 계좌 자동 선택
    telegram_bot_token: str = ""
    telegram_chat_id: str = ""
    anthropic_api_key: str = ""     # Claude API: 재료 판단·전략 후보 제안
    dart_api_key: str = ""          # 금융감독원 DART Open API (국내 공시)
    naver_client_id: str = ""       # 네이버 검색 API (뉴스)
    naver_client_secret: str = ""

    def masked(self) -> dict:
        def m(s: str) -> str:
            return "" if not s else (s[:4] + "…" + s[-2:] if len(s) > 8 else "••••")
        return {k: m(v) for k, v in asdict(self).items()}


@dataclass
class ApiSettings:
    rest_base: str = "https://openapi.tossinvest.com"
    ws_url: str = "wss://openapi-ws.tossinvest.com/ws/v1"
    http_timeout_s: float = 8.0
    # 그룹별 초당 한도 (overview.md 기준, 응답 헤더 X-RateLimit-Limit 로 자동 보정)
    rate_limits: dict = field(default_factory=lambda: {
        "AUTH": 5, "ACCOUNT": 1, "ASSET": 5, "TRANSACTION": 5, "STOCK": 5, "STOCK_ALL": 1,
        "STOCK_TRADING_TREND": 10, "MARKET_INFO": 3, "MARKET_DATA": 15, "MARKET_DATA_CHART": 20,
        "RANKING": 5, "MARKET_INDICATOR_PRICE": 10, "MARKET_INDICATOR": 10, "MARKET_INDICATOR_CHART": 5,
        "SECTOR": 5, "SECTOR_RANKING": 5, "ORDER": 10, "ORDER_HISTORY": 5, "ORDER_INFO": 6,
        "CONDITIONAL_ORDER": 5, "CONDITIONAL_ORDER_HISTORY": 10,
    })
    # 피크 시간(09:00~09:10) 한도
    peak_rate_limits: dict = field(default_factory=lambda: {"ORDER_INFO": 3})
    rate_safety: float = 0.8  # 한도의 80%만 사용
    ws_ping_interval_s: int = 60
    ws_stale_s: float = 8.0          # 장중 전체 수신이 이 시간 이상 끊기면 재연결
    symbol_stale_s: float = 10.0     # 종목별 무수신 경고 임계치
    ws_long_outage_alert_s: int = 60
    token_refresh_margin_s: int = 3600


@dataclass
class ScheduleSettings:
    preopen: str = "08:40"            # 토큰/시간동기/베이스라인/프리로드
    market_open: str = "09:00"
    no_entry_until: str = "09:05"     # 장 초반 진입 금지 (0이면 09:00과 동일하게)
    entry_cutoff: str = "15:10"       # 신규 진입 마감
    liquidation_start: str = "15:15"  # 장 마감 청산 시작
    liquidation_deadline: str = "15:19"  # 이 시각까지 미청산분은 시장가 강제
    closing_auction: str = "15:20"    # 종가 단일가 시작
    market_close: str = "15:30"
    report_at: str = "15:35"


@dataclass
class ScannerSettings:
    interval_s: int = 20
    watch_slots: int = 20             # WS 구독 슬롯 (보유 종목은 별도로 항상 유지)
    replay_top: int = 150             # 리플레이 전용: 그날 거래대금(하루 전체) 상위 몇 종목을 장중 순위에 넣을지 (실전엔 영향 없음)
    min_price: int = 1000             # 동전주 제외
    max_price: float = 0.0            # 이 가격보다 비싸면 제외 (0 = 상한 없음). 동전주 탭이 가격대를 나눌 때
    min_trading_amount: int = 5_000_000_000   # 당일 거래대금 최소 50억
    change_min: float = 0.02          # +2%
    change_max: float = 0.12          # +12%
    overheat_block: float = 0.22      # +22% 이상 추격 금지
    min_rvol: float = 3.0             # 2026-11-30~12-07 실데이터 리플레이: 2.0 대비 거래 수↓, 비용 부담↓
    # 후보 종목을 가져올 순위 (여러 개면 합침). 미국은 거래대금 상위가 대형주뿐이라 상승률 상위를 더함
    ranking_kinds: list = field(default_factory=lambda: ["MARKET_TRADING_AMOUNT"])
    allow_etf: bool = False
    allow_preferred: bool = False
    exclude_symbols: list = field(default_factory=list)  # 장기 보유 종목 등 봇이 건드리지 않을 종목
    rvol_lookback_days: int = 5
    vi_cooldown_s: int = 300          # VI 해제 후 진입 보류 시간
    spike_block_pct: float = 0.05     # 최근 3분 내 +5% 이상 단발 급등이면 추격 금지
    min_amt5m: float = 0.0            # 최근 5분 거래대금 하한 (단기 수급이 몰린 종목만, 0 = 안 씀). 12-14 제주항공 같은 종목 후보


@dataclass
class RegimeSettings:
    enabled: bool = True
    indices: list = field(default_factory=lambda: ["KOSPI", "KOSDAQ"])
    index_drop_lock: float = -0.015   # 전일 대비 -1.5% 이하 신규 매수 잠금
    min_lock_s: int = 0               # 한 번 잠기면 이 시간(초)은 풀지 않음 (0 = 바로 풀림). 12-09: -1.5% 근처에서 20분에 20번 넘게 잠김·해제
    ma_period_5m: int = 20
    below_ma_bars: int = 3            # 5분봉 20이평 하회 연속 N봉이면 잠금
    rth_only: bool = True             # 5분봉 이평은 정규장 봉만으로 (미국 프리마켓의 얇은 흔들림으로 개장 후 잠기지 않게.
                                      # 자동 판단 리플레이도 정규장 분봉만 쓰므로 실거래와 같은 기준이 된다)
    flash_drop_pct: float = 0.015     # 종목 단기 급락 감지 (window 내 -1.5%)
    flash_window_s: int = 5
    flash_cooldown_s: int = 180
    # 하락장 대응: 시장 필터가 매수를 잠근 동안에만 이 인버스 ETF 들을 감시·매매 (비우면 끔)
    inverse_symbols: list = field(default_factory=list)
    inverse_exit_on_unlock: bool = False   # 잠금이 풀리면(시장 회복) 인버스 보유분을 바로 정리
    # signal: 인버스도 평소 단타 신호로 매매 / hold: 잠금이 inverse_wait_min 분 이어지면 사서 잠금 동안 보유
    inverse_mode: str = "signal"
    inverse_wait_min: int = 15
    inverse_trail_atr: float = 4.0         # hold: 고점 - 1분 ATR × k 로 따라 올라가는 스톱
    inverse_max_entries: int = 3           # hold: 하루 최대 진입 횟수
    inverse_cooldown_min: int = 0          # hold: 인버스를 판 뒤 이 시간(분) 동안은 다시 사지 않음 (0 = 바로 다시 살 수 있음)
    inverse_min_drop: float = 0.0          # hold: 지수가 당일 이만큼 이상 내렸을 때만 인버스 (0 = 잠금만 보면 됨)
    # hold: 인버스 가격이 자기 VWAP 보다 이만큼 넘게 위면 사지 않고 눌릴 때까지 기다림 (0 = 안 봄).
    # 12-09 실제: 잠금 15분 뒤 20분 사이 1,254 → 1,260 로 오른 꼭대기 근처(VWAP 1,255 의 +0.4%)에서 삼
    inverse_max_vwap_ext: float = 0.0
    # hold: 인버스를 이 시간(분) 넘게 들었는데 손익이 ±inverse_flat_band 안이면 정리 (지수가 옆으로만 갈 때, 0 = 안 함)
    inverse_max_hold_min: int = 0
    inverse_flat_band: float = 0.003
    inverse_weight: float = 0.0            # hold: 인버스 한 번에 넣는 비중 (운용 금액 대비, 0 = 일반 종목과 같음)
    # 12-10: 비중을 60%→80% 로 올려도 같은 결과 = 1회 손실 한도(운용 금액의 0.5%)가 먼저 걸림 → 인버스만 따로 (0 = 일반과 같음)
    inverse_risk: float = 0.0
    # first: inverse_symbols 첫 번째만 / weakest: 그 순간 더 많이 내린 지수의 인버스 (코스피 114800 · 코스닥 251340)
    inverse_pick: str = "first"
    # 상승장 대응: 모든 지수가 당일 bull_min_up 이상 오르고 5분봉이 20이평 위에 bull_above_bars 봉 넘게 머무는 상태가
    # bull_wait_min 분 이어지면 지수 ETF 를 사서 보유 (고점 - 1분 ATR×k 스톱, 시장 잠금이나 강세가 꺾이면 정리). 비우면 끔
    bull_symbols: list = field(default_factory=list)
    bull_min_up: float = 0.005
    bull_above_bars: int = 3
    bull_wait_min: int = 15
    bull_trail_atr: float = 4.0
    bull_exit_on_weak: bool = True         # 강세 조건이 풀리면 바로 정리


@dataclass
class StrategySettings:
    name: str = "momentum_breakout"   # momentum_breakout | orb | pullback
    # ---- pullback (A급 타점: 돌파 → 눌림 → 재돌파) ----
    trading_windows: list = field(default_factory=list)  # [["09:05","10:15"],["14:20","14:50"]] 비우면 제한 없음
    max_turnover_rank: int = 0        # 필터 통과 종목 중 거래대금 순위 N위 이내만 (0=미사용)
    min_trade_strength: float = 0.0   # 체결강도 근사(틱 규칙) 최소값 %, 실시간 틱이 있을 때만 (0=미사용)
    min_close_location: float = 0.6  # 트리거 봉 종가가 봉 범위 상단 몇 % 이상 (매수 우위 대용)
    volume_spike_ratio: float = 1.5   # 트리거 봉 거래량 >= 직전 5봉 평균 × k
    ref_high_lookback: int = 15       # 1차 돌파 기준: 시초 5분 고가 또는 직전 N봉 최고가
    max_pullback_pct: float = 0.015   # 돌파 후 고점 대비 최대 눌림 폭
    pullback_touch_pct: float = 0.004  # 눌림 저점이 VWAP 또는 EMA9 에서 이 범위 이내까지 와야 인정
    pattern_timeout_min: float = 20.0  # 1차 돌파 후 이 시간 안에 재돌파가 없으면 패턴 폐기
    require_ema_trend: bool = True    # EMA9 > EMA20
    orb_minutes: int = 5              # ORB 시초 구간 길이(분)
    mode: str = "breakout"            # breakout | vwap_reclaim | both
    breakout_lookback: int = 5        # 직전 N개 1분봉 고점 돌파
    vol_mult: float = 3.0             # 신호봉 거래량 >= 직전 N봉 평균 * k (리플레이 결과 반영)
    max_vwap_extension: float = 0.03  # VWAP 대비 +3% 이상 이격 시 추격 금지
    min_body_ratio: float = 0.5       # 양봉 몸통 비율
    max_entries_per_symbol: int = 2
    entry_offset_ticks: int = 1       # 지정가 = 현재가 + N틱
    entry_window_end: str = ""        # 이 시각(현지) 이후 신규 진입 안 함. 빈 값이면 schedule.entry_cutoff 까지
    min_atr_cost_mult: float = 0.0    # 1분봉 ATR/가격 ≥ 왕복비용 × k 인 종목만 (0이면 미사용)
    # 12-10 급등주 미리 잡기 후보 (리플레이로 겨룸, 0 = 미사용)
    min_gap_pct: float = 0.0          # 오늘 시가가 전일 종가보다 이만큼 이상 높게 시작한 종목만 (시초 갭)
    max_gap_pct: float = 1.0          # 오늘 시가가 전일 종가보다 이만큼 넘게 높게 시작한 종목은 뺀다 (12-30 후보, 1.0 = 미사용)
    prev_day_min_change: float = 0.0  # 전일 등락률이 이만큼 이상인 종목만 (전일 급등주 다음 날)
    inst_buy5: bool = False           # 최근 5거래일(오늘 제외) 기관 순매수 합이 + 인 종목만 (국내). 12-14 사용자 기준 2번


@dataclass
class RiskSettings:
    capital: float = 10_000_000.0        # 운용자금(원). 일일 손실 한도·비중 계산 기준
    capital_max: bool = False         # True 면 운용 금액 = 토스 주문가능 전액 (조회할 때마다 따라감)
    # 자동(capital_max)일 때 늘 남겨 둘 현금: 계좌(현금 + 봇 보유 평가액)의 10%. 장기 모으기 매수·수수료·세금·
    # 급한 출금용 완충. 단타는 매일 현금으로 돌아오니 크게 둘수록 수익만 줄어 10% 로 둔다 (12-09)
    cash_keep_pct: float = 0.10
    use_account_equity: bool = False  # True면 매수가능금액+봇 포지션 평가액을 기준으로
    daily_loss_limit: float = 0.025   # -2.5% 도달 시 킬 스위치
    daily_profit_lock_pct: float = 0.0  # 당일 순손익이 +x% 이상이면 신규 진입 중단(번 돈 지키기, 0=미사용)
    # 운용 금액에 맞춰 보유 종목 수·종목당 비중·1회 위험을 자동으로 정한다 (execution/risk_manager.py: capital_tier)
    auto_scale: bool = True
    # 실전 성적 감속: 최근 N거래일 실현 손익 합계가 운용 금액의 -x% 이하면 매수 수량을 줄인다 (회복되면 자동 복귀)
    perf_slow_days: int = 5
    perf_slow_pct: float = 0.015
    perf_slow_factor: float = 0.5
    event_rules: bool = True          # 경제 일정(CPI·고용·FOMC·금통위·동시만기) 규칙 (자동 판단 표에서 끔과 비교)
    event_mode: str = "day_half"      # day_half 하루 종일 수량 절반 · open_skip 발표 직후 30분 쉼 · open_half 직후 60분 절반
    vol_scale: bool = False           # 지수 1분 변동성이 vol_cap 을 넘는 동안 수량 절반 (후보로 리플레이 검증)
    vol_cap: float = 0.0010           # 지수 1분 수익률 표준편차 (최근 30분)
    max_positions: int = 2
    max_weight: float = 0.4           # 종목당 최대 비중
    max_order_krw: int = 5_000_000    # 종목당 최대 투입금 (원)
    risk_per_trade: float = 0.005     # 1회 손절 시 운용자금 대비 최대 손실 (0이면 미사용)
    stop_mode: str = "fixed_or_swing"  # fixed | swing | atr | fixed_or_swing
    stop_loss_pct: float = 0.012
    min_stop_pct: float = 0.006       # 스윙저점이 너무 가까울 때 최소 손절폭
    atr_mult: float = 1.5
    orb_atr_frac: float = 0.1         # ORB 손절: 진입가 - 일봉 ATR × k
    # ---- 단계별 청산 (exit_mode="staged"): INITIAL → PARTIAL_SECURED → TRAILING ----
    exit_mode: str = "classic"        # classic | staged
    first_tp_pct: float = 0.015       # 1차 목표 (진입가 대비)
    first_tp_r: float = 0.0           # >0 이면 1차 목표 = 진입가 + 초기위험(R) × k (first_tp_pct 대신)
    first_tp_sell_ratio: float = 0.5  # 1차 목표 도달 시 매도 비율 (0이면 매도 없이 본절+트레일링만)
    breakeven_buffer_pct: float = 0.0  # 본절 스톱 = 진입가 × (1+버퍼). 0이면 왕복비용+0.02% 자동
    trailing_min_drop_pct: float = 0.008
    trailing_atr_multiplier: float = 1.5  # 트레일 폭 = max(고점×최소폭, 1분 ATR×k)
    initial_time_cut_sec: float = 240.0  # INITIAL 상태에서 이 시간 안에 고점 수익이 기준 미만이면 청산
    time_cut_peak_progress: float = 0.005
    exit_on_ema9: bool = False        # TRAILING 상태에서 1분봉 종가가 EMA9 아래면 청산
    exit_below_vwap: bool = False     # 1분봉 종가가 VWAP 아래로 내려오면 청산 (추세 깨짐, 조합 탐색 후보)
    max_hold_min: int = 0             # 이 시간(분) 넘게 들고 있으면 정리 (0 = 제한 없음, 조합 탐색 후보)
    min_stop_atr: float = 0.0         # 손절폭 최소 = 1분 ATR × k (노이즈에 털리지 않게, 0=미사용)
    take_profit_pct: float = 0.02     # 목표 수익 도달 시
    partial_take_ratio: float = 0.5   # 목표 도달 시 부분 익절 비율 (0이면 부분익절 없음)
    trail_activate_pct: float = 0.01  # +1% 이상에서 트레일링 활성
    trail_pct: float = 0.008          # 고점 대비 -0.8% 반락 시 청산
    breakeven_after_pct: float = 0.008  # +0.8% 도달 후 손절선을 본전(+비용)으로
    time_cut_min: float = 4.0
    time_cut_min_progress: float = 0.003  # 경과 시점 수익률이 +0.3% 미만이면 타임컷
    max_consecutive_rejects: int = 3
    reject_pause_s: int = 120
    catastrophe_stop: bool = True     # 서버측 조건주문 비상 손절
    catastrophe_stop_pct: float = 0.03
    # 비용 (수수료율은 API로 갱신, 거래세는 매도 시)
    commission_rate: float = 0.00015
    sell_tax_rate: float = 0.002      # 증권거래세(+농특세) — 실제 세율 확인 후 설정
    tax_exempt: set = field(default_factory=set)   # 매도 거래세가 없는 종목 (국내 ETF·ETN) — 실행 중 채워짐

    def tax_rate(self, symbol: str = "") -> float:
        return 0.0 if symbol and symbol in self.tax_exempt else self.sell_tax_rate
    slippage_ticks: int = 1           # 페이퍼 체결 시 시장가 슬리피지
    fill_penalty_ticks: int = 0       # 페이퍼·리플레이 체결을 이만큼 불리하게 (실거래 체결 측정으로 자동 보정)


@dataclass
class ExecutionSettings:
    reprice_after_s: float = 1.5      # 지정가 미체결 시 정정까지 대기
    max_reprices: int = 2
    entry_cancel_after_s: float = 6.0  # 진입 주문은 이 시간 내 미체결 잔량 취소 (추격 안 함)
    exit_market_after_reprices: bool = True
    urgent_exit_market: bool = True   # STOP_LOSS / KILL_SWITCH / MARKET_CLOSE 는 바로 시장가
    order_poll_s: float = 2.0         # WS 이벤트 누락 대비 상세 조회
    reconcile_interval_s: int = 15
    mismatch_safe_mode: bool = True
    use_orderbook: bool = True        # 진입 직전 호가 조회: 최우선 매도호가로 지정가, 스프레드 넓으면 진입 포기
    max_spread_pct: float = 0.004     # 매도·매수 호가 차이가 중간가의 이 비율보다 크면 진입 안 함
    open_protect_min: int = 15        # 개장 뒤 이 시간(분) 동안 체결 보호: 진입 호가 기준 절반·호가 없으면 진입 안 함,
                                      # 급하지 않은 청산은 시장가로 넘기지 않고 지정가로 더 따라감 (손절은 그대로 시장가)


@dataclass
class NotifySettings:
    telegram_enabled: bool = True
    daily_report: bool = True
    detail: bool = False              # 자세한 알림: 매수 보류·개장 브리핑·시장별 마감 리포트·실제 vs 리플레이·PC 깨어남
    missed_alerts: bool = False       # 실거래 매수 신호가 조건에 막히면 텔레그램 한 줄 (자세한 알림을 켤 때만)


@dataclass
class IntelSettings:
    """재료(뉴스·공시) 판단과 Claude 전략 후보 제안. 키가 있어야 동작하고, 매매 판단에는 아직 쓰지 않는다."""
    materials: bool = True            # 감시 종목 재료를 모아 Claude 가 호재·악재 판단 (기록·표시)
    candidates: bool = True           # 장 마감 뒤 Claude 가 전략 후보를 제안 → 리플레이 검증을 통과할 때만 사용
    budget_usd: float = 0.0           # 하루 Claude API 사용 상한 (달러, 국내·미국 합계). 0 = 제한 없음 (안전 한도 $20 은 따로)
    sec_email: str = ""               # 미국 공시(SEC EDGAR)용 연락처. 비우면 미국 재료는 받지 않음


@dataclass
class Settings:
    mode: str = "demo"               # demo | paper | live
    market: str = "KR"               # KR | US
    lane: str = ""                   # "" = 기본 단타, "penny" = 동전주 탭 (가격대·후보·파일이 따로)
    secrets: Secrets = field(default_factory=Secrets)
    api: ApiSettings = field(default_factory=ApiSettings)
    schedule: ScheduleSettings = field(default_factory=ScheduleSettings)
    scanner: ScannerSettings = field(default_factory=ScannerSettings)
    regime: RegimeSettings = field(default_factory=RegimeSettings)
    strategy: StrategySettings = field(default_factory=StrategySettings)
    risk: RiskSettings = field(default_factory=RiskSettings)
    execution: ExecutionSettings = field(default_factory=ExecutionSettings)
    notify: NotifySettings = field(default_factory=NotifySettings)
    intel: IntelSettings = field(default_factory=IntelSettings)
    ui_port: int = 8765
    wf_pick: str = ""                # 워크포워드가 고른 오늘 설정 이름 (data/active_params_*.json)
    wf_trade: bool = True            # False 면 워크포워드 판단상 오늘은 관망
    explore: bool = True             # 조합 탐색: 장이 끝난 뒤 PC 가 쉬는 동안 매매법 조합을 리플레이로 시험 (backtest/explore.py)
    demo_speed: float = 6.0          # demo 모드 시계 배속
    db_path: str = str(DATA_DIR / "daytrade.sqlite3")

    # ---- helpers ----
    @property
    def fkey(self) -> str:
        """시장별 파일 이름 조각: kr · us · kr_penny · us_penny"""
        return self.market.lower() + (f"_{self.lane}" if self.lane else "")

    def t(self, key: str) -> time:
        return _t(getattr(self.schedule, key))

    @property
    def profile(self):
        from core.market import MARKETS
        return MARKETS[self.market]

    def apply_strategy_preset(self) -> None:
        """ORB 는 '장 마감까지 보유 + ATR 손절', pullback 은 '단계별 청산'과 한 세트로 동작한다."""
        if self.strategy.name == "pullback":
            from strategy.pullback import pullback_preset
            for key, value in pullback_preset(self.market).items():
                sec, attr = key.split(".")
                setattr(getattr(self, sec), attr, value)
        if self.strategy.name == "orb":
            from strategy.orb import ORB_RISK_PRESET
            for key, value in ORB_RISK_PRESET.items():
                sec, attr = key.split(".")
                setattr(getattr(self, sec), attr, value)

    def apply_market_defaults(self) -> None:
        for key, value in self.profile.defaults.items():
            sec, attr = key.split(".")
            setattr(getattr(self, sec), attr, list(value) if isinstance(value, list) else value)

    @property
    def user_settings_path(self) -> Path:
        return USER_SETTINGS_PATH if self.market == "KR" else DATA_DIR / f"user_settings_{self.market.lower()}.json"

    # UI 에서 편집 가능한 항목 (섹션.키)
    EDITABLE = (
        "risk.capital", "risk.daily_loss_limit", "risk.max_positions", "risk.max_weight", "risk.max_order_krw",
        "risk.stop_loss_pct", "risk.trail_activate_pct", "risk.trail_pct", "risk.take_profit_pct",
        "risk.time_cut_min", "risk.time_cut_min_progress", "risk.catastrophe_stop",
        "scanner.change_min", "scanner.change_max", "scanner.min_rvol", "scanner.min_trading_amount",
        "strategy.mode", "strategy.max_entries_per_symbol", "regime.enabled",
        "strategy.name", "strategy.entry_window_end", "strategy.min_atr_cost_mult", "risk.orb_atr_frac",
        "risk.risk_per_trade",
    )

    def public_dict(self) -> dict:
        d = asdict(self)
        d["secrets"] = self.secrets.masked()
        return d

    def apply_overrides(self, overrides: dict) -> list[str]:
        """{"risk.stop_loss_pct": 0.01, ...} 형태. 적용된 키 목록 반환."""
        applied = []
        for key, value in overrides.items():
            if key not in self.EDITABLE:
                continue
            sec, attr = key.split(".")
            obj = getattr(self, sec)
            cur = getattr(obj, attr)
            try:
                if isinstance(cur, bool):
                    value = value if isinstance(value, bool) else str(value).lower() in ("1", "true", "on")
                elif isinstance(cur, int):
                    value = int(float(value))
                elif isinstance(cur, float):
                    value = float(value)
                else:
                    value = str(value)
            except (TypeError, ValueError):
                continue
            setattr(obj, attr, value)
            applied.append(key)
        return applied

    def save_user_overrides(self) -> None:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        out = {}
        for key in self.EDITABLE:
            sec, attr = key.split(".")
            out[key] = getattr(getattr(self, sec), attr)
        self.user_settings_path.write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")


def _apply_env_section(obj, prefix: str) -> None:
    for f in fields(obj):
        env_name = f"{prefix}_{f.name}".upper()
        cur = getattr(obj, f.name)
        if isinstance(cur, (dict, list)):
            continue
        cast = type(cur) if cur is not None else str
        v = _env(env_name, None, cast)
        if v is not None:
            setattr(obj, f.name, v)


def _apply_active_params(s: "Settings", body: dict | None = None, use_file: bool = True) -> bool:
    """워크포워드 결과(data/active_params_{market}.json)를 적용. 4일 넘게 지난 파일은 무시.
    body 를 주면 파일 대신 그 결정(pick·params)을 적용한다."""
    from datetime import datetime as _dt
    if body is None:
        if not use_file:
            return False
        path = DATA_DIR / f"active_params_{s.fkey}.json"
        if not path.exists():
            return False
        try:
            body = json.loads(path.read_text(encoding="utf-8"))
            age = (_dt.now() - _dt.fromisoformat(body["generated_at"])).total_seconds()
        except (ValueError, KeyError, OSError):
            return False
        if age > 4 * 86400:
            return False
    params = body.get("params") or {}
    # 백테스트(make_settings)와 똑같이: 기본 전략에서 출발 → 전략 프리셋 → 후보의 개별 값
    s.strategy.name = params.get("strategy.name", "momentum_breakout")
    s.apply_strategy_preset()
    for key, value in params.items():
        sec, attr = key.split(".")
        if hasattr(s, sec) and hasattr(getattr(s, sec), attr):
            setattr(getattr(s, sec), attr, value)
    s.wf_pick = body.get("pick") or ""
    s.wf_trade = bool(body.get("trade", True))
    return True


def set_env_value(path: Path, key: str, value: str) -> None:
    """.env 의 한 줄만 바꾼다 (없으면 추가). 주석·다른 값은 그대로."""
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        lines = []
    for i, ln in enumerate(lines):
        if ln.strip().startswith(f"{key}="):
            lines[i] = f"{key}={value}"
            break
    else:
        lines.append(f"{key}={value}")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    except OSError:
        pass
    import os as _os2
    _os2.environ[key] = value


def load_settings(mode: str | None = None, env_file: str | Path | None = None, market: str = "KR",
                  active: dict | bool = True, lane: str = "") -> Settings:
    """active: True 면 자동 판단 결과(active_params)를 적용, dict 면 그 결정(pick·params)을 대신 적용 (후보 전략 페이퍼)."""
    """market='US' 면 미국 기본값을 깔고, 환경변수는 US_ 접두(예: US_RISK_CAPITAL)를 우선 적용한다."""
    if load_dotenv is not None:
        load_dotenv(env_file or ENV_PATH, override=False)
    s = Settings()
    s.market = market.upper()
    s.apply_market_defaults()
    s.secrets = Secrets(
        client_id=_env("TOSS_CLIENT_ID", ""),
        client_secret=_env("TOSS_CLIENT_SECRET", ""),
        account_seq=_env("TOSS_ACCOUNT_SEQ", ""),
        telegram_bot_token=_env("TELEGRAM_BOT_TOKEN", ""),
        telegram_chat_id=_env("TELEGRAM_CHAT_ID", ""),
    )
    for sec in ("api", "schedule", "scanner", "regime", "strategy", "risk", "execution", "notify"):
        if s.market == "KR":
            _apply_env_section(getattr(s, sec), sec)
        else:
            if sec in ("api", "notify"):
                _apply_env_section(getattr(s, sec), sec)
            _apply_env_section(getattr(s, sec), f"{s.market}_{sec}")
    s.mode = mode or _env("BOT_MODE", s.mode)
    s.risk.cash_keep_pct = max(0.0, min(0.5, _env("CASH_KEEP_PCT", s.risk.cash_keep_pct, float)))
    s.notify.detail = _env("NOTIFY_DETAIL", s.notify.detail, bool)
    s.explore = _env("EXPLORE", s.explore, bool)
    s.notify.missed_alerts = s.notify.detail
    s.intel.materials = _env("AI_MATERIALS", s.intel.materials, bool)
    s.intel.candidates = _env("AI_CANDIDATES", s.intel.candidates, bool)
    s.intel.budget_usd = _env("AI_BUDGET_USD", s.intel.budget_usd, float)
    if s.intel.budget_usd == 1.0 and not _env("AI_BUDGET_SET", False, bool):
        s.intel.budget_usd = 0.0       # 예전 기본값($1)은 사용자가 정한 게 아니라 '제한 없음'으로 (직접 정한 값은 그대로)
    s.intel.sec_email = _env("SEC_EMAIL", s.intel.sec_email)
    s.ui_port = _env("UI_PORT", s.ui_port, int)
    excl = _env("SCANNER_EXCLUDE_SYMBOLS" if s.market == "KR" else f"{s.market}_SCANNER_EXCLUDE_SYMBOLS", "")
    if excl:
        s.scanner.exclude_symbols = [x.strip() for x in excl.split(",") if x.strip()]
    if s.market != "KR":
        s.db_path = str(DATA_DIR / f"daytrade_{s.market.lower()}.sqlite3")
    if lane:
        # 동전주 탭: 환경변수(메인 단타용 가격 하한 등)보다 나중에 덮어써 가격대가 섞이지 않게
        from config.penny import apply_lane
        apply_lane(s, lane)
        s.db_path = str(DATA_DIR / f"daytrade_{s.fkey}.sqlite3")
    # 전략·청산 값은 자동 판단(active_params)이 정한다. 예전 화면 설정(user_settings.json)은 더 이상 적용하지 않음
    if not _apply_active_params(s, active if isinstance(active, dict) else None, use_file=bool(active)):
        s.apply_strategy_preset()
    # 실거래 체결 측정으로 보정한 페이퍼·리플레이 체결 불리함 (틱)
    try:
        calib = json.loads((DATA_DIR / f"exec_calib_{s.fkey}.json").read_text(encoding="utf-8"))
        s.risk.fill_penalty_ticks = int(calib.get("penalty_ticks", 0))
    except (OSError, ValueError):
        pass
    if s.mode not in ("demo", "paper", "live"):
        raise ValueError(f"알 수 없는 모드: {s.mode}")
    return s
