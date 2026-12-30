"""엔진: 모든 모듈을 묶고 스케줄을 돌린다.

모드
- demo : 가상 시세(DemoMarket) + 가상 체결(PaperBroker). API 키 불필요. 시계 배속.
- paper: 토스 실시간 시세 + 가상 체결. 실제 주문 없음. (토스는 모의투자 서버가 없음)
- live : 토스 실시간 시세 + 실제 주문. UI 에서 '실거래 시작'을 눌러야 진입 시작.
"""
from __future__ import annotations

import asyncio
import copy
import json
import logging
import math
import time
from datetime import date, datetime, time as dtime, timedelta

from broker.base_client import BrokerError
from broker.demo_market import DemoMarket, demo_start_time
from broker.paper_broker import PaperBroker
from broker.toss_client import TossClient
from config.settings import Settings
from core.clock import Clock, MarketSchedule, Phase, SimClock
from core.events import EventBus
from core.live_lock import MSG as LOCK_MSG, REASON as LOCK_REASON, live_lock
from core.market import fmt_money, fmt_px
from core.repeat_log import first_warn
from core.models import (BROKER_STATUS_MAP, Candle, EntrySignal, ExitReason, OrderState, OrderType, Position,
                         Purpose, Side, Tick, new_client_id)
from core.ticks import round_to_tick
from core.timesync import ntp_offset
from core.tasks import spawn
from execution.order_manager import OrderManager
from execution.portfolio import Portfolio
from execution.reconciler import Reconciler
from execution.risk_manager import RiskManager
from market_data.candle_builder import CandleBuilder
from market_data.regime_filter import RegimeFilter
from market_data.scanner import Scanner
from notify.telegram import Notifier
from storage.logger_db import LoggerDB, build_report, format_report
from strategy.momentum_breakout import make_strategy

TF_SEC = {"3m": 180, "5m": 300, "15m": 900, "30m": 1800, "60m": 3600, "1d": 86400}   # 차트 봉 단위 (12-11 요청)
log = logging.getLogger("engine")



SNAP_EVERY_S = 120      # 수급·호가 기록 주기 (초)
SNAP_MAX = 20           # 한 번에 기록할 최대 종목 수
BRIEF_MIN = 10          # 개장 몇 분 전에 브리핑을 보내나
# 실거래 옆 페이퍼의 기본 가상 운용 금액: 자동 판단 리플레이와 같은 기준 (실거래 금액과 상관없이 따로)
PAPER_CAPITAL = {"KR": 10_000_000.0, "US": 7_000.0}


def _reason_kind(reason: str) -> str:
    """시장 필터 잠금 이유의 종류만 (예: "QQQ -1.65% 급락" → "QQQ 급락"). 숫자 변화는 무시."""
    if not reason:
        return ""
    sym = reason.split(" ", 1)[0]
    return f"{sym} {'급락' if '급락' in reason else '이평'}"


RESUME_WINDOW_S = 600


def resume_mark(on: bool) -> dict:
    """업데이트·모드 전환으로 껐다 켤 때 '실행 중이던 상태 이어가기' 표시 (10분 동안 유효)."""
    return {"on": bool(on), "at": time.time()}


def resume_ok(v) -> bool:
    if isinstance(v, dict):
        return bool(v.get("on")) and time.time() - float(v.get("at") or 0) < RESUME_WINDOW_S
    return bool(v)                       # 예전 형식 (true/false)

class Engine:
    def __init__(self, settings: Settings, clock: Clock | None = None, md=None, trading=None, shadow: bool = False,
                 variant: str = "paper", lane_live: bool = False):
        self.s = settings
        # shadow: 실거래 엔진 옆에서 따로 도는 페이퍼 엔진. 시세 연결만 같이 쓰고 주문·자동 판단·알림·장기 모으기는 하지 않는다
        # variant: "paper" = 지금 전략 페이퍼, "cand" = 후보 전략 페이퍼 (DB·일지를 따로 쓴다)
        self.shadow = bool(shadow)
        self.variant = variant if self.shadow else ""
        # 동전주 탭이 실거래로 올라간 경우: 시세 배선·알림은 탭(shadow)처럼, 주문·잔고는 실제 계좌 (메인 단타와 종목 표시로 나눔)
        self.lane_live = bool(lane_live and self.shadow and self.variant == "penny")
        from execution.claims import MAIN
        self.claim_owner = f"{self.variant}:{settings.market}" if self.lane_live else MAIN
        self._claim_grace: dict[str, float] = {}
        self.cash_reserve = lambda: 0.0       # Runner: 메인 단타 실거래는 동전주 실거래 몫(아직 안 쓴 돈)을 빼고 굴린다
        self.trend_reserve = lambda: 0.0      # Runner: 중기 추세 실거래 몫 중 아직 ETF 로 안 바꾼 돈
        self.trend_syms: set[str] = set()     # 중기 추세 ETF (보유 구분용)
        self.managed_extra: set[str] = set()  # 밤사이 보유 등 프로그램이 따로 관리하는 종목
        self.my = None                        # 내 주식 지킴이 (실거래 메인 엔진만)
        self.toss_month: dict | None = None   # 토스 기준 이번 달 판매수익 (main 이 10분마다 넣음)
        self.lane_info = None                 # Runner: 동전주 탭 상태 (화면 표시용)
        self.cand: dict | None = None         # 후보 전략 정보 (variant cand)
        if self.shadow:
            settings.mode = "live" if self.lane_live else "paper"
        self.peer = None                      # shadow 일 때 같은 시장의 실거래 엔진 (환율·주문가능 표시만 빌려 씀)
        self.mode = settings.mode
        self.market = settings.market
        self.prof = settings.profile
        self.tz = self.prof.tz
        if clock is None:
            clock = SimClock(demo_start_time(market=self.market), settings.demo_speed) if self.mode == "demo" \
                else Clock(self.tz)
        self.clock = clock
        self.db = LoggerDB(settings.db_path, self.mode)
        self.events = EventBus()
        self.schedule = MarketSchedule(settings)
        self.notifier = Notifier(settings, self.mode, self.prof.label)

        self._owns_clients = md is None
        if md is not None:
            # 외부 주입 (시장 리플레이, 국내·미국 공유 토스 클라이언트)
            self.md = md
            self.trading = trading or PaperBroker(settings, clock, through_full=True)   # 실시간 페이퍼 (리플레이는 trading 을 직접 줌)
        elif self.mode == "demo":
            # 데모는 화면·흐름 시연용: 신호가 자주 나오도록 거래량 조건만 완화 (실전 설정에는 영향 없음)
            settings.strategy.vol_mult = min(settings.strategy.vol_mult, 1.6)
            settings.scanner.min_rvol = min(settings.scanner.min_rvol, 2.0)
            if self.market == "US":
                settings.scanner.min_trading_amount = min(settings.scanner.min_trading_amount, 2_000_000)
            self.md = DemoMarket(clock, market=self.market)
            self.trading = PaperBroker(settings, clock)
            self.md.paper = self.trading
        elif self.mode == "paper":
            self.md = TossClient(settings, is_peak=self._is_peak, is_market_hours=self._is_market_hours,
                                 trading_enabled=False)
            self.trading = PaperBroker(settings, clock, through_full=True)
        else:
            self.md = TossClient(settings, is_peak=self._is_peak, is_market_hours=self._is_market_hours,
                                 trading_enabled=True)
            self.trading = self.md
        self.paper = self.trading if isinstance(self.trading, PaperBroker) else None

        self.candles = CandleBuilder()
        self.scanner = Scanner(settings, self.md, self.candles, clock, self.db, self.events)
        self.scanner.forced = self._forced_watch
        self.scanner.price_cap = lambda: self.risk.max_affordable_price() if getattr(self, "risk", None) else None
        self.regime = RegimeFilter(settings, self.md, self.candles, clock)
        self.strategy = make_strategy(settings)
        self._tick_strategy = getattr(self.strategy, "tick_driven", False)
        self.pf = Portfolio(settings)
        self.risk = RiskManager(settings, self.pf, clock)
        self.risk.live_lock = self.live_locked
        self._lock_since = None
        self._inv_try_at = None
        self._strong_since = None
        self._bull_try_at = None
        self._sync_inverse()
        self.om = OrderManager(settings, self.trading, self.pf, self.risk, clock, self.db, self.events,
                               last_price=self.last_price, sec_type=self.scanner.security_type,
                               name_of=self.scanner.name)
        self.rec = Reconciler(settings, self.trading, self.pf, self.om, self.risk, clock, self.db, self.events,
                              name_of=self.scanner.name)
        if self.mode == "live":
            # 12-11: 봇 주문(최근 7일 진입 − 청산)으로 설명되는 수량만 봇 몫. 나머지는 사용자가 토스에서 산 주식
            self.rec.bot_net = lambda sym: self.db.bot_net_qty(sym, (self.day - timedelta(days=7)).isoformat())
            self.rec.on_change = lambda sym: self._schedule_cat_sync(sym)
        if self.mode == "live":
            from execution.claims import claims
            if self.lane_live:       # 동전주 실거래: 자기 표시 종목만 인수 (메인 단타 보유를 가져오지 않게)
                self.rec.adopt_only = lambda: claims().mine(self.claim_owner, self.market)
            else:                    # 메인 단타: 동전주 탭이 표시한 종목은 대조·인수에서 뺀다
                self.rec.skip = lambda: claims().others(MAIN, self.market)

        # 배선 (토스 클라이언트를 국내·미국 엔진이 공유하면 시장별로 등록)
        if self.shadow:
            self._tap = f"{self.variant}:{self.market}"
            self.md.add_follower(self._tap, self.market, on_tick=self._on_tick, on_reconnected=self._on_ws_reconnected)
            if self.lane_live:
                # 표시된 종목의 주문·조건주문 알림은 이 엔진으로 (나머지는 메인 단타로)
                self.md.add_owner(self.claim_owner, on_order_update=self.om.on_broker_update,
                                  on_conditional_update=self._on_conditional)
        elif isinstance(self.md, TossClient):
            self.md.register(self.market, on_tick=self._on_tick, on_reconnected=self._on_ws_reconnected,
                             on_alert=self._alert, is_market_hours=self._is_market_hours,
                             **({"on_order_update": self.om.on_broker_update,
                                 "on_conditional_update": self._on_conditional} if self.trading is self.md else {}))
        else:
            self.md.on_tick = self._on_tick
            self.md.on_reconnected = self._on_ws_reconnected
        if self.trading is not self.md:
            self.trading.on_order_update = self.om.on_broker_update
            self.trading.on_conditional_update = self._on_conditional
        self.candles.on_close.append(self._on_bar_close)
        self.candles.open_at = self._regular_open          # 정규장 전 봉은 지표에 넣지 않는다 (리플레이와 같은 기준)
        self.scanner.on_watch_changed = self._on_watch_changed
        self.om.on_entry_filled = self._entry_filled
        self.om.on_exit_filled = lambda sym: (self._schedule_cat_sync(sym), self._refresh_chart_marks(sym))
        self.om.on_position_closed = self._on_position_closed
        self.om.on_order_done = self._notify_fill
        self.om.on_alert = self._alert
        self.om.estimate_costs = self.mode == "live" and (not self.shadow or self.lane_live)   # 토스 체결 알림의 수수료·세금 0 → 요율로 추정
        self.om.on_slippage = self._on_slippage
        from storage.journal import Journal
        self.journal = Journal(self._journal_dir(), self.market, self.mode, self.tz,
                               enabled=self.mode in ("paper", "live") and isinstance(self.md, TossClient))
        self.om.journal = self.journal
        self._entry_meta: dict[str, dict] = {}
        self._jmin = ""
        self._flows: dict[str, tuple[float, dict | None]] = {}   # 종목별 오늘 수급 (외국인·기관·프로그램) 캐시
        self._inst: dict[str, tuple[str, dict]] = {}             # 종목별 날짜별 기관·외국인 순매수 (하루 한 번)
        self._inst_wait: set[str] = set()
        self._flow_at = 0.0
        self._near_day = None
        self._near: dict[str, int] = {}
        self._near_last: list[dict] = []
        # 재시작해도 화면이 비지 않게: 지난 활동 기록과 마지막 감시 종목을 불러온다
        for row in self.db.recent_logs(150):
            self.events.log_history.append(row)
        self._last_watch = self.db.kv_get("last_watch", None)
        self._watch_saved = 0.0
        self.account: dict = {}       # 실제 토스 계좌 주문가능금액 (페이퍼에서도 조회만)
        self.fx_krw: float | None = None   # 미국장: 1달러 = ?원
        if self.mode == "demo" and self.market == "US":
            self.fx_krw = 1350.0               # 데모: 원화 환산 표시를 볼 수 있게 고정 환율
        if isinstance(self.md, TossClient):
            self.om.get_book = self.md.get_orderbook
        self._slip: dict[str, list[float]] = {}
        self._today_pick = settings.wf_pick or ("pn_base" if settings.lane == "penny" else "mom_base")
        self.last_compare = ""
        self.rec.on_alert = self._alert

        # 사용자 킬스위치는 해제할 때까지 재시작·날짜가 바뀌어도 유지
        # 프로그램을 켜거나 모드를 바꾸면 '정지' 상태로 시작한다. ▶ 시작을 눌러야 신규 매수.
        # 예외: 매매 중에 업데이트로 재시작한 경우에는 이전 상태(실행 중)를 이어간다.
        # (리플레이·백테스트 엔진은 해당 없음: 화면에서 쓰는 실제 앱 엔진만 정지 상태로 시작)
        self.interactive = isinstance(self.md, TossClient) or self.mode == "demo"
        if not self.interactive or self.shadow:
            # 리플레이(자동 판단·실제 vs 리플레이 비교) 엔진은 알림·리포트를 보내지 않는다 (휴대폰에 가짜 리포트가 가지 않게)
            # 실거래 옆 페이퍼도 알림은 보내지 않는다 (실거래 알림과 섞이지 않게, 화면에서만 확인)
            self.notifier.enabled = False
            self.notifier.quiet = True
            self.om.quiet = not self.interactive
        if self.shadow:
            # 실거래 옆 페이퍼는 항상 자동 매매 (알고리즘 개선용 기록을 끊김 없이 쌓는다)
            self.risk.manual_pause = False
            # 가상 운용 금액은 실거래와 따로: 정해 둔 값, 없으면 리플레이와 같은 기본값 (실거래 금액·주문가능을 따라가지 않음)
            cap = float(self.db.kv_get("shadow_capital", 0) or 0) or PAPER_CAPITAL.get(self.market, settings.risk.capital)
            settings.risk.capital = cap
            settings.risk.capital_max = False
            if self.paper is not None:
                self.paper.cash = cap
        elif self.interactive:
            # 12-10 밤: 업데이트가 깨져 손으로 다시 설치하니(10분 넘게 지남) 정지 상태로 켜졌다 → 사용자가 마지막으로
            # 누른 상태(시작/정지)를 기억해 그대로 켠다. 업데이트·모드 전환 표시(10분)도 계속 인정
            self.risk.manual_pause = not (resume_ok(self.db.kv_get(f"resume_running:{self.market}", False, shared=True))
                                          or bool(self.db.kv_get(f"user_run:{self.market}", False, shared=True)))
            # 12-10: 예전엔 읽자마자 지워서, 업데이트 설치가 켜진 프로그램을 한 번 더 껐다 켜자(설치 두 번 실행) 정지 상태로 켜졌다.
            # 이제 10분 동안은 유효하게 두고, 사용자가 정지를 누르면 그때 지운다
        self.saver = None
        self._saver_px_at = 0.0
        if self.interactive and self.market == "KR" and not self.shadow:
            from execution.saver import Saver
            self.saver = Saver(self.db)
        if self.interactive and self.mode == "live" and not self.shadow and isinstance(self.md, TossClient):
            from execution.my_stocks import MyStocks
            self.my = MyStocks(self)
        self.tuner = None
        # 자동 판단: 실제 앱 엔진 + 동전주 탭 (동전주는 가상이어도 자기 후보를 따로 겨룬다)
        if self.mode in ("paper", "live") and isinstance(self.md, TossClient) and (not self.shadow or self.variant == "penny"):
            from backtest.auto_tune import AutoTuner
            self.tuner = AutoTuner(settings, self.md)
            if not self.shadow and not self.tuner.lane:
                self.tuner.explore_stop = self._explore_stop_hard   # 본 계산 뒤 같은 묶음으로 조합 탐색 (12-10)
        self._tune_task: asyncio.Task | None = None
        self._exploring = False               # 조합 탐색 중 (_tune_task 를 같이 써서 장 시작 때 함께 멈춤)
        self.collected: dict = {}             # 동전주 분봉 쌓기 (그날 한 번)
        self._snap_task: asyncio.Future | None = None
        self._intel_task: asyncio.Future | None = None
        self.intel = None                     # 재료(뉴스·공시) + Claude 판단: 화면에서 쓰는 실제 앱 엔진만
        if self.interactive and self.mode != "demo" and not self.shadow:
            try:
                from intel.materials import Materials
                self.intel = Materials(self)
            except Exception as e:  # noqa: BLE001
                log.warning("재료 기능을 켜지 못했습니다: %r", e)
        self.cap_plan: dict | None = None     # 자금 배분 판단이 정한 총액 기준 운용 금액 제안 (실거래)
        self.cap_target: float | None = None
        self._tune_wait = ""
        self.on_cash_changed = None               # Runner: 주문가능이 바뀌면 자금 배분 판단을 바로 다시
        self.others_busy = lambda: False      # Runner 가 '어느 시장이든 장중이면 True' 로 바꿔 끼움
        self._tuned_day: str | None = None
        self._profile_dirty = False
        self._apply_auto_hold()
        self.guard: dict = {}
        try:
            self._apply_guard()                       # 재시작해도 안전장치 단계 유지
        except Exception:  # noqa: BLE001
            first_warn(log, "안전장치 읽기 실패")

        self.phase = Phase.CLOSED
        self.day: date = self.clock.now().date()
        self.selected: str | None = None
        self._tasks: list[asyncio.Task] = []
        self._stopping = False
        self._cat_tasks: dict[str, asyncio.Task] = {}
        self._cat_ids: dict[str, tuple[str, int, float]] = {}   # symbol -> (cond_id, qty, trigger)
        self._kill_handled = False
        self._liq_started = False
        self._deadline_forced = False
        self._report_sent_day: str | None = None
        self._ui_prices: dict[str, float] = {}
        self._ws_alerted = False
        self.clock_skew: float | None = None
        self.started_at = self.clock.now()
        self.status_msg = ""

    # ------------------------------------------------------------------ 헬퍼
    def _journal_dir(self):
        from config.settings import DATA_DIR as _DD
        return _DD / ("journal" if self.variant in ("", "paper") else f"journal_{self.variant}")

    def _is_peak(self) -> bool:
        return self.schedule.is_peak(self.clock.now())

    def _is_market_hours(self) -> bool:
        return self.phase in (Phase.OPENING, Phase.TRADING, Phase.NO_NEW_ENTRY, Phase.LIQUIDATION)

    def _is_busy(self) -> bool:
        """무거운 계산을 피해야 하는 때: 장중이거나 개장 준비(개장 20~30분 전)부터."""
        # self.phase 는 첫 시계 틱 전에는 아직 '장 마감'이라, 시작 직후 다른 시장 계산이 장중에 시작됐다 (12-09 01:10).
        # 시각으로 바로 계산한다
        try:
            ph = self.schedule.phase(self.clock.now())
        except Exception:  # noqa: BLE001
            ph = self.phase
        return ph in (Phase.PREOPEN, Phase.OPENING, Phase.TRADING, Phase.NO_NEW_ENTRY, Phase.LIQUIDATION)

    def live_locked(self) -> bool:
        """실거래 잠금으로 이 엔진이 새로 사지 못하는 상태인가 (토스 실제 주문을 내는 엔진만. 가상 매매·리플레이는 늘 False)."""
        return self.mode == "live" and isinstance(self.trading, TossClient) and live_lock().on

    def last_price(self, symbol: str) -> float | None:
        ser = self.candles.series.get(symbol)
        if ser and ser.last_price:
            return ser.last_price
        p = self.pf.positions.get(symbol)
        return p.last_price if p else None

    def log(self, level: str, msg: str, cat: str = "engine") -> None:
        now = self.clock.now()
        if getattr(self, "interactive", True):
            getattr(log, {"warn": "warning"}.get(level, level), log.info)(
                ({"cand": "[후보] ", "penny": f"[{self.market} 동전주] "}.get(getattr(self, "variant", ""), "[페이퍼] ") + msg)
                if getattr(self, "shadow", False) else msg)
        else:                       # 자동 판단용 리플레이 엔진: 과거 날짜를 돌리는 기록이라 실행 로그(bot.log)를 어지럽히지 않게
            log.debug("[리플레이] %s", msg)
        self.db.log_event(now, level, cat, msg)
        self.events.publish("log", {"ts": now.isoformat(), "level": level, "cat": cat, "msg": msg})

    def _alert(self, kind: str, msg: str) -> None:
        self.log("warn" if kind not in ("KILL_SWITCH",) else "error", msg, "alert")
        self.notifier.fire(kind, msg, throttle_s=60)

    # ------------------------------------------------------------------ 시작/종료
    # ------------------------------------------------------------------ 체결 품질
    def _on_slippage(self, purpose: str, ticks: float, bps: float, qty: int) -> None:
        a = self._slip.setdefault(purpose, [0.0, 0.0, 0])
        a[0] += ticks
        a[1] += bps
        a[2] += 1

    def exec_stats(self) -> dict:
        out = {}
        for k in ("ENTRY", "EXIT"):
            t, b, n = self._slip.get(k, [0.0, 0.0, 0])
            out[k.lower()] = {"ticks": round(t / n, 2) if n else None, "bps": round(b / n, 1) if n else None, "n": n}
        return out

    def _compare_due(self) -> bool:
        """오늘(시장 현지) 장이 끝났고, 오늘 실제 vs 리플레이를 아직 기록하지 않았나."""
        if self.tuner is None or self.day != self.clock.now().astimezone(self.tz).date() or not self.tuner.session_done():
            return False
        from backtest.auto_tune import _read_calib
        try:
            hist = _read_calib(self.tuner.calib_path).get("history") or []
        except Exception:  # noqa: BLE001
            hist = []
        return not any(h.get("day") == self.day.isoformat() for h in hist)

    def _compare(self, day: str, pick: str, pct: float, n: int, slip: dict) -> None:
        """오늘 실제 결과와 같은 날 리플레이를 비교해 알림 (백테스트를 믿어도 되는지 매일 확인)."""
        try:
            rep = self.tuner.compare_today(day, pick, pct, n, slip, self.mode == "live")
        except Exception as e:  # noqa: BLE001
            self.log("warn", f"실제·리플레이 비교 실패: {e}")
            return
        if not rep:
            return

        def sl(d):
            parts = [f"{k_ko} {d[k]['ticks']:+.1f}틱" for k, k_ko in (("entry", "진입"), ("exit", "청산"))
                     if d and d.get(k) and d[k].get("ticks") is not None]
            return " / ".join(parts) or "체결 없음"
        doc = rep.get("doctor") or {}
        self._doctor = doc or self.__dict__.get("_doctor")
        txt = (f"{day} 실제 {rep['actual_pct'] * 100:+.2f}% ({rep['actual_trades']}회) · "
               f"같은 날 리플레이 {rep['replay_pct'] * 100:+.2f}% ({rep['replay_trades'] or 0}회) · "
               f"차이 {rep['gap'] * 100:+.2f}%p\n체결 불리함: 실제 {sl(rep['live_slip'])}, 리플레이 {sl(rep['replay_slip'])}"
               + (f"\n리플레이 체결 보정 {rep['penalty_ticks']}틱 적용 중" if rep.get("penalty_ticks") else "")
               + (f"\n가상 결과가 리플레이보다 꾸준히 나빠 체결 보정을 {rep['lane_bump']}틱으로 올렸습니다" if rep.get("lane_bump") else "")
               + (f"\n진단: {doc['verdict']} · {doc['text']} → {doc['action']}" if doc.get("verdict") not in (None, "기록 부족") else ""))
        g = rep.get("guard")
        if g:
            txt += f"\n실거래 안전장치: {g['text']}"
            self._apply_guard(g, rep.get("guard_prev", 0))
        self.last_compare = txt
        self.journal.write(self.clock.now(), "compare", **rep)
        from storage.day_report import write_day_report
        write_day_report(self)
        self.log("info", "실제 vs 리플레이: " + txt.replace("\n", " · "))
        self.notifier.fire("COMPARE", "실제 vs 리플레이\n" + txt, 0)

    GUARD_TXT = {1: "수량 절반", 2: "신규 매수 멈춤 (페이퍼는 계속)"}

    def _apply_guard(self, g: dict | None = None, prev: int | None = None) -> None:
        """실거래 안전장치 (12-10): 최근 5일 실제가 리플레이보다 1%p 넘게 나쁘면 수량 절반, 10일 2%p 넘게 나쁘면 신규 매수 멈춤.
        차이가 0.5%p 안으로 돌아오면 원래대로. 실거래 메인 엔진에만."""
        if self.mode != "live" or getattr(self, "shadow", False) or self.tuner is None:
            return
        if g is None:
            from backtest.auto_tune import _read_calib
            try:
                g = _read_calib(self.tuner.calib_path).get("guard") or {}
            except Exception:  # noqa: BLE001
                g = {}
        lv = int(g.get("level", 0) or 0)
        self.risk.guard_factor = 0.5 if lv == 1 else 1.0
        msg = f"실거래 안전장치: {g.get('text', '')} → {self.GUARD_TXT.get(lv, '')}"
        if lv == 2:
            self.risk.auto_hold = msg
        elif self.risk.auto_hold.startswith("실거래 안전장치"):
            self.risk.auto_hold = ""
        self.guard = {"level": lv, **{k: g.get(k) for k in ("gap5", "gap10", "n", "text")}}
        if prev is not None and prev != lv:
            what = self.GUARD_TXT.get(lv, "원래 수량으로 돌아감")
            self._alert("GUARD", f"{msg if lv else '실거래 안전장치 풀림: ' + g.get('text', '')} ({what})")

    def doctor_view(self) -> dict | None:
        """자동 진단 (최근 실제 vs 리플레이). 비교 기록은 장 마감 뒤에만 늘어나므로 한 번 읽어 두고 비교 때 갱신."""
        if self.tuner is None:
            return None
        d = self.__dict__.get("_doctor")
        if d is None:
            from backtest.auto_tune import _read_calib
            from backtest.doctor import diagnose
            try:
                cal = _read_calib(self.tuner.calib_path)
                d = diagnose(cal.get("history") or [], int(cal.get("penalty_ticks", 0) or 0))
            except Exception:  # noqa: BLE001
                d = {}
            self._doctor = d
        return d or None

    def _paper_ignores_hold(self) -> bool:
        """12-24 사용자 요청: 자동 판단이 관망이어도 가상 매매(페이퍼·후보·동전주 탭)는 기본 전략으로 계속 산다.
        예전엔 페이퍼도 실거래를 따라 관망해 가상매매 수익 기록이 0건으로 남았다. 실제 계좌로 매매하는 엔진은 그대로 관망."""
        return bool(getattr(self, "shadow", False)) and not getattr(self, "lane_live", False)

    def _apply_auto_hold(self) -> None:
        if not self.s.wf_trade and Engine._paper_ignores_hold(self):
            if self.risk.auto_hold.startswith("자동 판단"):
                self.risk.auto_hold = ""
        elif not self.s.wf_trade:
            self.risk.auto_hold = "자동 판단: 최근 성적이 모든 전략에서 기준 미달이라 오늘은 관망"
        elif self.risk.auto_hold.startswith("자동 판단"):
            self.risk.auto_hold = ""

    def _fkey(self) -> str:
        """파일 이름 조각: kr · us · kr_penny (동전주 탭은 자동 판단 파일을 따로 쓴다)"""
        s = getattr(self, "s", None)
        return getattr(s, "fkey", None) or self.market.lower()

    def _default_pick(self) -> str:
        return "pn_base" if getattr(getattr(self, "s", None), "lane", "") == "penny" else "mom_base"

    def auto_label(self) -> str:
        from backtest.auto_tune import label
        if not self.s.wf_trade and not self.s.wf_pick and Engine._paper_ignores_hold(self):
            base = label(self._default_pick()) if getattr(self.s, "lane", "") else "모멘텀 돌파 (기본)"
            return f"{base} · 관망일 때도 가상 매매"
        if self.s.wf_pick or not self.s.wf_trade:
            return label(self.s.wf_pick)
        return label(self._default_pick()) if getattr(self.s, "lane", "") else "모멘텀 돌파 (기본)"

    def reload_profile(self) -> None:
        """자동 판단 결과(active_params)를 다시 읽어 전략·청산 설정을 통째로 교체. 포지션이 없을 때만."""
        from config.settings import load_settings
        fresh = load_settings(self.s.mode, market=self.market, lane=getattr(self.s, "lane", ""))
        # 실행 중 정해진 값은 유지: 거래세 면제 종목 · 토스에서 받은 실제 수수료율 · 페이퍼/동전주의 가상 운용 금액
        keep = {"tax_exempt": set(self.s.risk.tax_exempt), "commission_rate": self.s.risk.commission_rate}
        if self.shadow:
            keep.update(capital=self.s.risk.capital, capital_max=False)
        for sec in ("strategy", "risk", "scanner", "regime"):
            getattr(self.s, sec).__dict__.update(vars(getattr(fresh, sec)))
        for k, v in keep.items():
            setattr(self.s.risk, k, v)
        self._sync_inverse()
        self.s.wf_pick, self.s.wf_trade = fresh.wf_pick, fresh.wf_trade
        self.strategy = make_strategy(self.s)
        self._tick_strategy = getattr(self.strategy, "tick_driven", False)
        self._apply_auto_hold()
        self._profile_dirty = False
        if not self._is_market_hours():
            self._today_pick = self.s.wf_pick or self._default_pick()
        self.log("info", f"자동 판단 적용: {self.auto_label()}")

    def _follow_peer(self) -> None:
        """페이퍼(실거래 옆 가상 매매)는 실거래와 같은 전략으로. 12-09: 실거래는 아침 자동 판단으로 '거래량 2배부터'로
        바뀌었는데 페이퍼는 새벽에 켜질 때 읽은 기본 전략(거래량 3배) 그대로라, 같은 카페24 신호(거래량 2.7배)를
        실거래는 사고 페이퍼는 막았다. 후보·동전주 탭은 자기 전략이 따로라 제외. 보유·주문이 없을 때만 바꾼다."""
        peer = getattr(self, "peer", None)
        if (not self.shadow or peer is None or getattr(self, "variant", "") in ("cand", "penny")
                or peer.s.wf_pick == self.s.wf_pick and peer.s.wf_trade == self.s.wf_trade):
            return
        if self.pf.positions or self.om.active_orders():
            return
        keep = {"capital": self.s.risk.capital, "capital_max": False, "tax_exempt": set(self.s.risk.tax_exempt),
                "commission_rate": self.s.risk.commission_rate}     # 페이퍼 가상 운용 금액·수수료율은 그대로
        for sec in ("strategy", "risk", "scanner", "regime"):
            getattr(self.s, sec).__dict__.update(copy.deepcopy(vars(getattr(peer.s, sec))))
        self.s.risk.__dict__.update(keep)
        self.s.wf_pick, self.s.wf_trade = peer.s.wf_pick, peer.s.wf_trade
        self._sync_inverse()
        self.strategy = make_strategy(self.s)
        self._tick_strategy = getattr(self.strategy, "tick_driven", False)
        self._apply_auto_hold()
        self._profile_dirty = False
        self._today_pick = self.s.wf_pick or self._default_pick()
        self.log("info", f"실거래와 같은 전략으로 맞춤: {self.auto_label()}")

    def _maybe_start_tune(self, reason: str) -> None:
        if self.tuner is None or (self._tune_task and not self._tune_task.done()):
            return
        if self.others_busy():
            # 다른 시장이 장중이면 토스 API 를 실시간 매매에 양보하고 나중에 한다
            self._tune_wait = reason
            self.tuner.status = "다른 시장 장중이라, 장이 모두 끝나면 다음 전략을 계산합니다"
            return
        self._tuned_day = self.day.isoformat()
        # 12-10: 예전엔 '장 마감' 계산일 때만 비교해서, 미국은 06:00 계산이 '오늘 성적 채우기'로 돌거나 재시작 뒤 '시작'으로 돌아
        # 실제 vs 리플레이가 한 번도 기록되지 않았다 (exec_calib_us 에 실거래 기록 0) → 오늘 장이 끝났고 아직 비교 안 했으면 이유와 상관없이
        traded_day = self.day.isoformat() if self.s.wf_trade and self._compare_due() else None
        traded_pick = self._today_pick
        try:      # 재시작하면 메모리의 오늘 거래 목록이 비므로 기록(DB)에서 센다
            rows = self.db.trades_for_day(self.day.isoformat())
        except Exception:  # noqa: BLE001
            rows = []
        n_today = max(len(self.pf.trades), len(rows))
        pnl = self.pf.daily_pnl()
        if not self.pf.trades and not self.pf.positions and rows:      # 재시작 뒤: 메모리 손익이 비어 기록에서 합친다
            pnl = sum(float(r.get("net") or 0) for r in rows)
        actual = (pnl / self.risk.capital if self.risk.capital else 0.0, n_today, self.exec_stats())

        async def go():
            self.log("info", f"자동 판단 시작 ({reason}): 후보 전략을 최근 거래일로 다시 비교합니다")
            try:
                res = await self.tuner.run()
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001 — 실패해도 매매는 기존 설정으로 계속
                if self._stopping:              # 종료·모드 전환 중이면 조용히 끝낸다 (DB 가 이미 닫혔을 수 있음)
                    return
                self.tuner.status = f"자동 판단 실패: {e!r}. 기존 전략을 유지합니다"
                self.log("warn", self.tuner.status)
                self._tune_wait = reason        # 10분 뒤 확인 때 다시 시도
                return
            if self._stopping:
                return
            self.log("info", self.tuner.status)
            self.journal.write(self.clock.now(), "auto", **res)
            if res.get("ranking"):
                self.log("info", "최근 성적: " + ", ".join(f"{n} {v:+.2f}%" for n, v in res["ranking"]))
            if traded_day:
                self._compare(traded_day, traded_pick, *actual)
            if not getattr(self.s, "lane", ""):
                self._guard("가상 매매 비교", self._compare_shadows)
            self._profile_dirty = True
            if not self.pf.positions and not self._is_market_hours():
                self.reload_profile()
            await self._guard_async("AI 전략 후보", lambda: self._ai_propose(res))
            if self._explore_ready():
                await self._explore_run()           # 이어서 조합 탐색 (본 계산·AI 후보 검증이 기다리면 바로 양보)

        self._tune_task = asyncio.create_task(go())

    # ------------------------------------------------------------------ 조합 탐색 (backtest/explore.py)
    def _explore_ready(self) -> bool:
        """조합 탐색을 시작해도 되나: 실제 앱의 단타 엔진, 장 밖(다른 시장도), 기다리는 본 계산 없음."""
        if (self.tuner is None or self.shadow or self.mode not in ("paper", "live") or self._stopping
                or not getattr(self.s, "explore", True)):
            return False
        try:
            if self.tuner.needs_today():               # 오늘 성적 칸이 먼저
                return False
        except Exception:  # noqa: BLE001
            pass
        return not self._explore_stop()

    def _explore_stop_hard(self) -> bool:
        """본 계산 묶음으로 이어 하는 탐색을 멈출 조건 (본 계산 중이라 '본 계산 먼저' 같은 조건은 빼고)."""
        if self._stopping or not getattr(self.s, "explore", True):
            return True
        return self._is_market_hours() or self.others_busy()

    def _explore_stop(self) -> bool:
        """탐색을 멈춰야 하나 (리플레이 스레드가 하루 계산할 때마다 부른다 · 읽기만 함)."""
        if self._stopping or not getattr(self.s, "explore", True):
            return True
        if self._is_busy() or self._is_market_hours() or self.phase not in (Phase.CLOSED, Phase.AFTER):
            return True
        if self.others_busy() or self._tune_wait:
            return True
        if self.phase == Phase.AFTER and self._tuned_day != self.day.isoformat():
            return True                              # 오늘 장 마감 뒤 본 계산이 먼저
        try:
            return self._active_stale()              # 다음 거래일 전략을 다시 정해야 하면 그게 먼저
        except Exception:  # noqa: BLE001
            return True

    async def _explore_run(self) -> None:
        from backtest import explore
        prev = self.tuner.status
        before = {e.get("t"): e.get("text") for e in explore.load(self.market).get("events", [])}
        self._exploring = True
        try:
            msg = await explore.session(self.tuner, self._explore_stop)
            if msg:
                self.log("info", msg, "auto")
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001 — 탐색이 실패해도 매매·자동 판단은 그대로
            self.log("warn", f"조합 탐색 실패: {e!r} (다음에 다시 합니다)", "auto")
        finally:
            self._exploring = False
            if self.tuner is not None:
                self.tuner.status = prev
        for ev in explore.load(self.market).get("events", []):
            t = ev.get("text", "")
            if ev.get("t") in before or not any(w in t for w in ("올림:", "앞으로 검증 통과", "내림:")):
                continue
            self.notifier.fire("EXPLORE", f"[{self.prof.label}] 조합 탐색: {t}", throttle_s=0)

    async def _collect_penny(self, day: str) -> None:
        """동전주 분봉을 매일 장 마감 뒤 쌓아 둔다 (자동 판단이 그날 못 돌아도 기록이 남게)."""
        try:
            n = await self.tuner.collect_today()
            self.collected = {"day": day, "n": n, "at": self.clock.now().strftime("%H:%M")}
            if n:
                self.log("info", f"동전주 분봉 쌓기: 최근 2거래일 {n}종목 저장 (리플레이 기록이 하루씩 늘어남)", "auto")
            else:
                self.log("warn", "동전주 분봉 쌓기: 받은 종목이 없습니다 (가격대·거래대금 조건에 맞는 종목 없음, 다음 장외에 다시)", "auto")
        except Exception as e:  # noqa: BLE001
            self.collected = {"day": day, "n": 0, "err": repr(e)[:80]}
            self.log("warn", f"동전주 분봉 쌓기 실패: {e!r} (내일 다시)", "auto")

    @staticmethod
    def _queue_view() -> dict:
        try:
            from backtest.auto_tune import queue_view
            return queue_view()
        except Exception:  # noqa: BLE001
            return {}

    def _start_explore(self) -> None:
        if self._tune_task is not None and not self._tune_task.done():
            return
        self._tune_task = asyncio.create_task(self._explore_run())

    async def _ai_propose(self, res: dict) -> None:
        """자동 판단이 끝난 뒤 하루 한 번 Claude 에 새 전략 후보를 받는다. 받은 후보는 다음 계산에서 똑같이 리플레이로 검증된다."""
        if self.intel is None or not self.s.intel.candidates or not self.intel.claude.ready or self._stopping:
            return
        if res.get("anomaly"):
            return                                   # 자료가 이상한 날은 제안받지 않는다
        from backtest import ai_candidates
        from backtest.walkforward import candidates
        from execution.allocation import edge_of
        body = self.tuner._read()
        ed = edge_of(self)
        extra = {"live_trades": {"n": ed["n"], "profit_factor_recent": ed["pf20"], "grade": ed["grade"]},
                 "near_miss_today": dict(self._near) if self._near_day == self.day else {},
                 "picked_recently": [self.s.wf_pick or "mom_base"], "auto_judge": res.get("why", "")}
        new = await ai_candidates.propose(self.market, self.intel.claude, body.get("matrix", {}), body.get("detail", {}),
                                          candidates(self.market), extra)
        if new:
            self.log("info", "AI 전략 후보 " + ", ".join(f"'{c['name']}'" for c in new) + ": 리플레이로 검증합니다 (통과해야만 사용)", "auto")
            self._tune_wait = "AI 후보 검증"

    async def start(self) -> None:
        self.log("info", f"엔진 시작 · 모드 {self.mode} · 자동 판단 전략: {self.auto_label()}")
        if not self.s.wf_trade and Engine._paper_ignores_hold(self):
            self.log("info", "자동 판단은 관망이지만 가상 매매는 기본 전략으로 계속합니다")
        elif not self.s.wf_trade:
            self.log("warn", "자동 판단: 최근 성적이 기준 미달이라 오늘은 관망합니다")
        if not self.interactive:
            pass
        elif self.risk.manual_pause:
            self.log("info", "정지 상태로 시작했습니다. ▶ 시작을 누르면 자동 매매를 시작합니다 (보유 종목 손절·익절 관리는 항상 동작)")
        else:
            self.log("info", "업데이트 전 실행 상태를 이어서 자동 매매를 계속합니다")
        self._restore_state()
        if self.mode == "live" and not self.shadow:
            try:
                n_t, n_o = self.db.split_adopted("live")
                if n_t or n_o:
                    self.log("info", f"사용자 주식을 판 기록 {n_t}건(주문 {n_o}건)을 봇 장부에서 뺐습니다 "
                                     f"(봇이 직접 산 적 없는 종목, 12-11 손오공 등)", "risk")
            except Exception as e:  # noqa: BLE001
                log.warning("인수 거래 분리 실패 %r", e)
        self._guard("실거래 비용 다시 계산", self._backfill_costs)
        self._guard("페이퍼 상태 점검", self._check_shadow_cash)
        self._guard("가상 체결 방식 표시", self._mark_fill_model)
        try:
            await self.md.start()
            if self.trading is not self.md:
                await self.trading.start()
        except BrokerError as e:
            self.status_msg = f"브로커 연결 실패: {e.code} {e.message}"
            self.log("error", self.status_msg)
            if e.ip_blocked and not isinstance(self.md, TossClient):      # 토스 클라이언트는 스스로 한 번만 알린다
                self._alert("IP_BLOCKED", "허용 IP 가 아닙니다. 토스증권 WTS > 설정 > Open API > 허용 IP 에 이 PC 의 공인 IP 를 등록하세요.")
        await self._preopen_tasks(initial=True)
        loops = [self._scheduler_loop(), self._scanner_loop(), self._regime_loop(), self._order_loop(),
                 self._reconcile_loop(), self._persist_loop(), self._ui_loop(), self._account_loop()]
        self._tasks = [asyncio.create_task(c) for c in loops]
        self._tune_check_at = 0.0

    def _tuned_after_close(self) -> bool:
        """오늘 장 마감 뒤에 만든 자동 판단 결과가 있고 비교 방식도 같으면 True."""
        from config.settings import DATA_DIR
        import json as _json
        try:
            gen = datetime.fromisoformat(_json.loads((DATA_DIR / f"active_params_{self._fkey()}.json")
                                                     .read_text(encoding="utf-8"))["generated_at"])
        except (OSError, ValueError, KeyError):
            return False
        if gen.tzinfo is None:
            gen = gen.replace(tzinfo=datetime.now().astimezone().tzinfo)
        now = self.clock.now()
        close = now.replace(hour=self.schedule.close_t.hour, minute=self.schedule.close_t.minute, second=0, microsecond=0)
        return now.date() == close.date() and gen.astimezone(close.tzinfo) >= close and not self._active_stale()

    def _active_stale(self) -> bool:
        """자동 판단을 다시 해야 하나: 결정이 20시간 넘었거나, 앱 업데이트로 비교 방식(표 버전)이 바뀌었을 때."""
        from config.settings import DATA_DIR
        import json as _json
        p = DATA_DIR / f"active_params_{self._fkey()}.json"
        try:
            act = _json.loads(p.read_text(encoding="utf-8"))
            gen = datetime.fromisoformat(act["generated_at"])
        except (OSError, ValueError, KeyError):
            return True
        try:
            from backtest.auto_tune import mver
            mv = mver(self._fkey().split("_")[0].upper())
            if act.get("matrix_v") != mv:
                return True        # 결정이 예전 비교 방식으로 나온 것 (계산 도중 저장된 표만 새 방식이어도 다시 계산)
            v = _json.loads((DATA_DIR / f"wf_matrix_{self._fkey()}.json").read_text(encoding="utf-8")).get("v")
            if v != mv:
                return True        # 예: 1.1.43 의 국내 지수 수정처럼 비교 방식이 바뀐 뒤에는 다음 장 전에 다시 계산
        except (OSError, ValueError):
            return True
        if gen.tzinfo is None:                 # write_active 는 PC 현지 시각(시간대 없이)으로 적는다
            gen = gen.replace(tzinfo=datetime.now().astimezone().tzinfo)
        return (self.clock.now() - gen).total_seconds() > 20 * 3600   # 엔진 시계 (실전은 실제 시각)

    async def stop(self) -> None:
        self.journal.close()
        if self._stopping:
            return
        self._stopping = True
        if self.shadow:
            self.md.remove_follower(self._tap)
            if self.lane_live:
                self.md.remove_owner(self.claim_owner)
                self._claim_grace = {}
                self._claim_sync()                   # 보유가 남아 있으면 표시도 남긴다 (다시 켤 때 메인이 가져가지 않게)
        self._cache_index_bars(force=True)       # 종료 직전까지의 지수 분봉도 남긴다
        if self._snap_task and not self._snap_task.done():
            self._snap_task.cancel()
        if self._intel_task and not self._intel_task.done():
            self._intel_task.cancel()
        if self.intel is not None:
            try:
                await self.intel.close()
            except Exception:  # noqa: BLE001
                pass
        if self._tune_task and not self._tune_task.done():
            self._tune_task.cancel()            # 자동 판단 계산 중이면 중단 (닫힌 연결·DB 를 건드리지 않게)
        self.log("info", "종료 중: 진입 주문 취소, 상태 저장")
        try:
            await asyncio.wait_for(self.om.cancel_all(Purpose.ENTRY, "프로그램 종료"), 5)
        except (asyncio.TimeoutError, Exception):
            pass
        if self.pf.positions:
            self.log("warn", f"보유 {len(self.pf.positions)}종목을 남긴 채 종료합니다. 재실행 시 자동 인수됩니다."
                     + (" (서버측 비상 손절 유지)" if self.s.risk.catastrophe_stop and self.mode == "live" else ""))
        self._persist_state()
        for t in self._tasks:
            t.cancel()
        # 감시 종목 준비(분봉 받기) 작업도 멈춘다 (12-09: 모드 전환 뒤 닫힌 연결로 받으려다 AssertionError 가 쌓였다)
        prep = [t for t in getattr(self.scanner, "_prep_tasks", {}).values() if not t.done()]
        for t in prep:
            t.cancel()
        await asyncio.gather(*self._tasks, *prep, return_exceptions=True)
        clients = {id(self.md): self.md, id(self.trading): self.trading} if self._owns_clients else \
            ({id(self.trading): self.trading} if self.trading is not self.md else {})
        for c in clients.values():
            try:
                await c.close()
            except Exception:
                pass
        await self.notifier.close()
        self.db.close()

    # ------------------------------------------------------------------ 상태 저장/복원
    def _backfill_costs(self) -> None:
        """1.1.71 전 실거래 기록은 토스 체결 알림의 수수료·세금이 0 이라 비용 없이 저장됐다. 한 번만, 요율로 다시 계산한다
        (페이퍼·리플레이와 같은 기준으로 비교되게). 거래세가 없는 ETF(인버스·지수)는 수수료만."""
        if self.shadow or not self.interactive or self.db.kv_get(f"cost_fix_v1:{self.market}", False, shared=True):
            return
        r = self.s.risk
        exempt = set(r.tax_exempt) | set(self.s.regime.inverse_symbols or []) | set(self.s.regime.bull_symbols or [])
        rows = self.db._query("""SELECT id, symbol, qty, entry_price, exit_price, gross FROM trades
                                 WHERE mode='live' AND ABS(COALESCE(costs,0)) < 1e-9 AND qty > 0""")
        n = 0
        for t in rows:
            q, ep, xp = float(t["qty"]), float(t["entry_price"] or 0), float(t["exit_price"] or 0)
            if ep <= 0 or xp <= 0:
                continue
            tax = 0.0 if t["symbol"] in exempt else r.sell_tax_rate
            costs = q * ep * r.commission_rate + q * xp * (r.commission_rate + tax)
            if costs <= 0:
                continue
            self.db._exec("UPDATE trades SET costs=?, net=? WHERE id=?", (costs, float(t["gross"] or 0) - costs, t["id"]))
            n += 1
        self.db.kv_set(f"cost_fix_v1:{self.market}", True, shared=True)
        if n:
            self.log("info", f"예전 실거래 {n}건의 손익에 수수료·세금을 요율로 다시 넣었습니다 (토스 체결 알림이 0 으로 보내던 것)")

    def _check_shadow_cash(self) -> None:
        """실거래 옆 페이퍼: 보유가 없는데 가상 현금이 정한 금액과 10% 넘게 다르면 바로잡고 알린다 (12-09 같은 섞임 조기 발견)."""
        if not self.shadow or self.paper is None or self.pf.positions:
            return
        cap = float(self.s.risk.capital)
        if cap > 0 and abs(self.paper.cash - cap) > cap * 0.10:
            self.log("warn", f"페이퍼 가상 현금이 {fmt_money(self.market, self.paper.cash)}로 정한 금액 "
                             f"{fmt_money(self.market, cap)}과 달라 맞췄습니다 (보유 없음)", "risk")
            self.paper.cash = cap

    def _kv_day(self) -> str:
        """하루 상태(포지션·가상 현금 등) 저장 키. 실거래 옆 페이퍼는 'sh:' 를 붙여 예전 '페이퍼 모드' 기록과 섞이지 않게
        (12-09: 예전 페이퍼 모드의 가상 현금 50만원을 실거래 옆 페이퍼가 이어받아 1,000만원 대신 50만원으로 돌았음)."""
        return ("sh:" if self.shadow else "") + self.day.isoformat()

    def _restore_state(self) -> None:
        d = self.day.isoformat()
        k = self._kv_day()
        self.risk.load_state(self.db.kv_get(f"{k}:risk"))
        db_entries = self.db.entries_for_day(d)
        for s, n in db_entries.items():
            self.risk.entries_today[s] = max(self.risk.entries_today.get(s, 0), n)
        self.pf.realized_today = self.db.realized_for_day(d)
        base = self.db.kv_get(f"{k}:baseline")
        if base is not None:
            self.pf.baseline = {k: int(v) for k, v in base.items()}
        for p in self.db.kv_get(f"{k}:positions", []) or []:
            pos = Position(p["symbol"], p.get("name", p["symbol"]), int(p["qty"]), float(p["avg_price"]),
                           datetime.fromisoformat(p["entry_time"]), initial_qty=int(p["qty"]),
                           peak_price=float(p.get("peak_price", p["avg_price"])),
                           stop_price=float(p.get("stop_price", 0)), initial_stop=float(p.get("initial_stop", 0)),
                           trail_active=bool(p.get("trail_active")), partial_taken=bool(p.get("partial_taken")),
                           breakeven_set=bool(p.get("breakeven_set")), entry_cost=float(p.get("entry_cost", 0)),
                           adopted=True)
            pos.catastrophe_id = p.get("catastrophe_id")
            pos.stage = p.get("stage", "INITIAL")
            self.pf.positions[pos.symbol] = pos
            if pos.catastrophe_id:
                self._cat_ids[pos.symbol] = (pos.catastrophe_id, pos.qty, 0.0)
        if self.paper is not None:
            self.paper.restore_state(self.db.kv_get(f"{k}:paper"))
        if self.risk.kill.active:
            self._kill_handled = False
            self.log("warn", f"오늘 일일 손실 한도에 이미 닿은 상태입니다: {self.risk.kill.reason}")
        if self.pf.positions:
            self.log("info", f"이전 실행의 포지션 {len(self.pf.positions)}건 복원")

    def _persist_state(self) -> None:
        k = self._kv_day()
        self.db.kv_set(f"{k}:risk", self.risk.to_state())
        self.db.kv_set(f"{k}:baseline", self.pf.baseline)
        self.db.kv_set(f"{k}:positions", [{
            "symbol": p.symbol, "name": p.name, "qty": p.qty, "avg_price": p.avg_price,
            "entry_time": p.entry_time.isoformat(), "peak_price": p.peak_price, "stop_price": p.stop_price,
            "initial_stop": p.initial_stop, "trail_active": p.trail_active, "partial_taken": p.partial_taken,
            "breakeven_set": p.breakeven_set, "entry_cost": p.entry_cost, "catastrophe_id": p.catastrophe_id,
            "stage": p.stage,
        } for p in self.pf.positions.values()])
        if self.paper is not None:
            self.db.kv_set(f"{k}:paper", self.paper.export_state())

    # ------------------------------------------------------------------ 장전 준비
    # ------------------------------------------------------------------ 경제 일정 · 자주 진 종목
    def _apply_events(self) -> None:
        """경제 일정: 미국 CPI·고용·FOMC, 국내 금통위·동시만기. 방식(risk.event_mode)에 따라 하루 종일 수량 절반 ·
        발표 직후 30분 신규 매수 쉼 · 발표 직후 60분 수량 절반. FOMC 는 발표 전 신규 매수 중단·보유 정리.
        자동 판단 리플레이에도 똑같이 들어가고, 방식별 후보를 같이 돌려 어느 쪽이 나은지 비교한다."""
        from core.econ import MODES, events, rules_for
        self.risk.event_rules, self.risk.event_reason = [], ""
        self.events_today = None
        self._event_flattened = False
        ev = events(self.clock.now().astimezone(self.tz).date(), self.market)
        on = bool(getattr(self.s.risk, "event_rules", True))
        mode = getattr(self.s.risk, "event_mode", "day_half") if on else "off"
        ev["rules_on"], ev["mode"], ev["mode_label"] = on, mode, MODES.get(mode, mode)
        self.events_today = ev
        self.risk.event_rules = rules_for(ev, mode, self.tz)
        if self.risk.event_rules:
            self.risk.event_reason = self.risk.event_rules[0]["reason"]
        if mode == "off":
            ev["flatten_at"] = None
        if ev["names"] and self.interactive and not self.shadow:
            rule = "" if not self.risk.event_rules else f" → {MODES.get(mode, mode)}"
            if ev["flatten_at"]:
                rule += f", {ev['no_entry_after'].strftime('%H:%M')} 부터 신규 매수 없음, {ev['flatten_at'].strftime('%H:%M')} 보유 정리"
            if mode == "off":
                rule = " (규칙 꺼짐)"
            self.log("info", f"오늘 경제 일정: {' · '.join(ev['names'])}{rule}", "schedule")
        if ev["stale"] and self.interactive and not self.shadow:
            self.log("warn", "경제 일정표가 끝났습니다. 자동 갱신이 실패하고 있으면 업데이트가 필요합니다", "schedule")

    async def _event_flatten(self, now: datetime) -> None:
        ev = getattr(self, "events_today", None)
        if not ev or not ev.get("flatten_at") or getattr(self, "_event_flattened", False) or not self._is_market_hours():
            return
        loc = now.astimezone(self.tz)
        if loc.date().isoformat() != ev["day"] or loc.time().replace(tzinfo=None) < ev["flatten_at"]:
            return
        self._event_flattened = True
        await self.om.cancel_all(Purpose.ENTRY, "FOMC 발표 전")
        if self.pf.positions:
            self.log("warn", f"FOMC 발표 전 보유 정리 — {len(self.pf.positions)}종목", "schedule")
        for sym, p in list(self.pf.positions.items()):
            if not p.exiting:
                p.exiting = True
                spawn(self._exit(sym, p.qty, ExitReason.TIME_CUT))

    def _refresh_autoblock(self) -> None:
        """자주 진 종목(최근 20거래일 3회 이상·승률 1/3 이하·수익률 합 -2% 이하)을 2주 동안 신규 매수에서 뺀다.
        실거래 DB(실거래+페이퍼 기록)로 정하고, 같은 시장의 페이퍼·후보 페이퍼도 같은 목록을 쓴다 (공정한 비교)."""
        from execution.insights import BLOCK_DAYS, losing_symbols
        src = (self.peer or self) if self.shadow else self
        db = src.db
        today = self.clock.now().astimezone(self.tz).date()
        iso = today.isoformat()
        st = db.kv_get("autoblock", {}, shared=True) or {}
        off = db.kv_get("autoblock_off", {}, shared=True) or {}
        # 12-10: 인버스·상승장 ETF 는 국면 대응 수단이라 빼지 않는다. 리플레이는 늘 살 수 있다고 계산하는데
        # 실거래만 2주 막히면 검증한 전략과 다르게 돈다 (12-10 KODEX 인버스가 이렇게 막혔음)
        hedge = set(self._inverse()) | set(self._bull())
        if not self.shadow:
            added = []
            gone = [v.get("name", k) for k, v in st.items() if k in hedge]
            st = {k: v for k, v in st.items() if k not in hedge}
            if gone:
                self.log("info", f"국면 대응 ETF 는 자주 진 종목 제외에서 뺍니다 (리플레이와 같게): {', '.join(gone)}", "scanner")
            for sym, a in losing_symbols(db).items():
                if sym in hedge or (st.get(sym) or {}).get("until", "") >= iso or off.get(sym, "") >= iso:
                    continue
                st[sym] = {"name": a["name"], "until": (today + timedelta(days=BLOCK_DAYS)).isoformat(), "since": iso,
                           "reason": f"자주 진 종목: 최근 {a['n']}회 중 {a['win']}승 · 수익률 합 {a['ret'] * 100:+.1f}%"}
                added.append(a["name"])
            st = {k: v for k, v in st.items() if v.get("until", "") >= iso}
            db.kv_set("autoblock", st, shared=True)
            if added:
                self.log("info", f"자주 진 종목을 2주 동안 신규 매수에서 뺍니다: {', '.join(added)}", "scanner")
        self.scanner.auto_block = {k: f"{v['reason']} ({v['until'][5:].replace('-', '/')}까지 제외)"
                                   for k, v in st.items() if v.get("until", "") >= iso and off.get(k, "") < iso
                                   and k not in hedge}
        self.autoblock_view = [{"symbol": k, "name": v.get("name", k), "reason": v["reason"], "until": v["until"]}
                               for k, v in sorted(st.items()) if k in self.scanner.auto_block]

    def unblock(self, sym: str) -> dict:
        src = (self.peer or self) if self.shadow else self
        st = src.db.kv_get("autoblock", {}, shared=True) or {}
        if sym not in st:
            return {"ok": False, "msg": "자동 제외 목록에 없는 종목입니다"}
        off = src.db.kv_get("autoblock_off", {}, shared=True) or {}
        off[sym] = st[sym]["until"]                 # 이번 제외 기간 동안은 다시 넣지 않는다
        src.db.kv_set("autoblock_off", off, shared=True)
        self._refresh_autoblock()
        for e in (getattr(src, "_shadows", None) or []):
            e._refresh_autoblock()
        self.log("info", f"{st[sym].get('name', sym)} 자동 제외를 풀었습니다", "scanner")
        return {"ok": True}

    def _load_strict(self) -> None:
        """체결이 나쁜 시간대(실거래 기록으로 장 마감 뒤 정함)를 불러와 그 시간대만 진입 조건을 좁힌다. 실거래만."""
        self.om.odd_alert = self.mode == "live" and not self.shadow and self.interactive
        if not self.om.odd_alert:
            self.om.strict_buckets = set()
            return
        from config.settings import DATA_DIR as _DD
        try:
            body = json.loads((_DD / f"entry_slip_{self.market.lower()}.json").read_text(encoding="utf-8"))
            self.om.strict_buckets = set(body.get("strict") or [])
        except (OSError, ValueError):
            self.om.strict_buckets = set()
        if self.om.strict_buckets:
            self.log("info", "체결이 나쁜 시간대라 진입 조건을 좁힙니다: " + ", ".join(sorted(self.om.strict_buckets)), "risk")

    async def _preopen_tasks(self, initial: bool = False) -> None:
        self._guard("체결 시간대", self._load_strict)
        self._guard("경제 일정", self._apply_events)
        self._guard("자주 진 종목", self._refresh_autoblock)
        # 토큰: 장중(약 7시간)에 만료되지 않도록 장 시작 전에 미리 갱신
        if isinstance(self.md, TossClient) and not self.shadow and self.md.token_expires_in() < 8 * 3600:
            try:
                v0 = getattr(self.md, "_token_version", None)
                await self.md.ensure_token(min_left=8 * 3600)
                if getattr(self.md, "_token_version", None) != v0:
                    self.log("info", "장 시작 전 접근 토큰 갱신 완료")
            except BrokerError as e:
                if e.ip_blocked or self.md.ip_blocked:       # 허용 IP 차단: 이미 따로 알렸다 (기록만)
                    self.log("warn", f"토큰 갱신 실패: {e.code} (허용 IP 차단)", "alert")
                else:
                    self._alert("TOKEN", f"토큰 갱신 실패: {e.code}")
        # 장 운영 시간 (조기개장·지연 대응)
        try:
            cal = await self.md.get_market_calendar(market=self.market)
            self.schedule.apply_calendar(cal)
            self.__dict__["_cal_day"] = self.clock.now().date().isoformat()
            self.journal.write(self.clock.now(), "calendar", raw=cal, open=str(self.schedule.open_t),
                               close=str(self.schedule.close_t), note=self.schedule.calendar_note)
            if self.schedule.calendar_note:
                self.log("warn", self.schedule.calendar_note)
            else:
                self.log("info", f"장 운영 시간 {self.schedule.open_t.strftime('%H:%M')}~"
                                 f"{self.schedule.close_t.strftime('%H:%M')} ({self.prof.label} 현지)")
            if self.schedule.holiday:
                self.log("info", "오늘은 휴장일입니다")
        except BrokerError as e:
            self.log("warn", f"장 운영 정보 조회 실패({e.code}) — 기본 시간표 사용")
        # 시간 동기화 점검
        if self.mode != "demo":
            off = await ntp_offset()
            if off is None and isinstance(self.md, TossClient):
                off = self.md.clock_skew_s
            self.clock_skew = off
            # 1분봉 매매에는 몇 초 차이는 영향이 거의 없음. Windows 기본 동기화 오차(1~3초)는 경고하지 않는다
            if off is not None and abs(off) > 5.0:
                self._alert("CLOCK", f"PC 시계가 {off:+.1f}초 어긋나 있습니다. Windows 설정 > 시간 및 언어 > 지금 동기화를 눌러 주세요.")
        # 수수료율 (토스 계좌의 실제 수수료. 페이퍼도 같은 값으로 계산)
        try:
            src = self.md if isinstance(self.md, TossClient) else self.trading
            rate = await src.get_commission_rate(market=self.market)
            if rate:
                self.s.risk.commission_rate = rate
                self.log("info", f"토스 수수료율 {rate * 100:.4f}% 적용 (매도 시 거래세·SEC 수수료는 별도 반영)")
        except BrokerError:
            pass
        # 베이스라인 (오늘 처음 실행일 때만)
        if self.db.kv_get(f"{self.day.isoformat()}:baseline") is None:
            try:
                base = await self.rec.snapshot_baseline()
                self.db.kv_set(f"{self.day.isoformat()}:baseline", base)
                if base and self.mode == "live":
                    self.log("info", f"기존 보유 {len(base)}종목은 봇 관리 대상에서 제외합니다")
            except BrokerError as e:
                self.log("warn", f"베이스라인 조회 실패: {e.code}")
        if initial:
            try:
                await self.rec.run()
            except Exception as e:  # pragma: no cover
                self.log("warn", f"초기 대사 실패: {e!r}")
            for sym in self.pf.positions:
                self._schedule_cat_sync(sym)

    # ------------------------------------------------------------------ 이벤트 핸들러
    def _on_tick(self, t: Tick) -> None:
        if t.ts.tzinfo is not self.tz:
            t.ts = t.ts.astimezone(self.tz)
        if self.paper is not None:
            self.paper.on_market_tick(t)
        self.candles.on_tick(t, self.clock.monotonic())
        self._ui_prices[t.symbol] = t.price
        self.regime.check_flash_drop(t.symbol)
        p = self.pf.positions.get(t.symbol)
        if p is not None:
            ser = self.candles.series.get(t.symbol)
            sig = self.risk.evaluate(p, t.price, self.clock.now(), self.scanner.security_type(t.symbol),
                                     ser.atr(14) if ser is not None else None)
            if sig is not None:
                p.exiting = True
                spawn(self._exit(sig.symbol, sig.qty, sig.reason, sig.note))
        elif self._tick_strategy and self.phase == Phase.TRADING and t.symbol in self.scanner.watch:
            ser = self.candles.series.get(t.symbol)
            if (ser is not None and ser.seeded and not self._past_entry_window() and not self._outside_windows()
                    and not self._day_gate(ser)):
                es = self.strategy.on_tick(t.symbol, t.price, ser, self.clock.now())
                if es is not None:
                    spawn(self._try_entry(es))

    async def _exit(self, symbol: str, qty: int, reason: ExitReason, note: str = "") -> None:
        if note:
            self.log("info", f"{self.scanner.name(symbol)} 청산 신호 {reason.value}: {note}", "signal")
        self.db.log_signal(self.clock.now(), symbol, reason.value, self.last_price(symbol) or 0, note)
        o = await self.om.submit_exit(symbol, qty, reason)
        p = self.pf.positions.get(symbol)
        if o is None and p is not None and not self.om.active_order(symbol):
            p.exiting = False

    def _entry_filled(self, sym: str, pos) -> None:
        if not pos.entry_meta and sym in self._entry_meta:
            pos.entry_meta = self._entry_meta.pop(sym)
        self._schedule_cat_sync(sym)
        self._refresh_chart_marks(sym)

    def _refresh_chart_marks(self, sym: str) -> None:
        """체결이 나면 보고 있는 차트에 매수·매도 표시를 바로 갱신 (DB 기록 직후에 읽도록 살짝 늦춤)."""
        if self.selected == sym:
            asyncio.get_event_loop().call_later(0.8, lambda: self.events.publish("chart", self.chart(sym)))

    def _features(self, sym: str) -> dict:
        """그 순간 종목 상태 (연구 일지·신호 기록용)."""
        ser = self.candles.series.get(sym)
        w = self.scanner.watch.get(sym)
        now = self.clock.now()
        f = {"strategy": self.s.strategy.name, "pick": self.s.wf_pick or self._default_pick(), "phase": self.phase.value,
             "regime": self.regime.lock_reason or ""}
        if w:
            f.update(rank=w.rank, change=w.change, amount=w.amount, score=w.score)
        if ser:
            last = ser.last_price
            vw = ser.vwap
            atr = ser.atr()
            f.update(last=last, vwap=vw, ema9=ser.ema9, ema20=ser.ema20, atr=atr, rvol=ser.rvol(now),
                     day_high=ser.day_high, day_low=ser.day_low,
                     vwap_dist=(last / vw - 1) if vw and last else None,
                     atr_pct=(atr / last) if atr and last else None)
        return f

    def _regular_open(self, ts: datetime) -> datetime:
        """ts 가 속한 날의 정규장 시작 (개장이 늦춰진 날은 그 시각). 틱마다 부르므로 날짜·개장 시각이 같으면 기억한 값을 쓴다."""
        t = ts.astimezone(self.tz)
        key = (t.date(), self.schedule.open_t)
        c = self.__dict__.get("_open_cache")
        if c is None or c[0] != key:
            c = self.__dict__["_open_cache"] = (key, datetime.combine(key[0], key[1], tzinfo=self.tz))
        return c[1]

    def _mark_fill_model(self) -> None:
        """가상 체결 계산 방식이 바뀐 뒤 처음 켜졌으면, 다음에 온전히 도는 거래일부터 가상매매 성적(단계)을 새로 센다."""
        if not self.interactive or self.mode != "paper" or not isinstance(self.trading, PaperBroker):
            return
        from broker.paper_broker import FILL_MODEL
        from execution.paper_stage import note_fill_model
        now = self.clock.now().astimezone(self.tz)
        first = now.date() if now.time().replace(tzinfo=None) < self.schedule.open_t else now.date() + timedelta(days=1)
        if note_fill_model(self.db, FILL_MODEL, first.isoformat()):
            self.log("info", f"가상 체결을 실거래에 맞게 바꿨습니다 (매수는 매도호가, 매도는 매수호가). 가상매매 성적은 {first.isoformat()} 부터 새로 셉니다", "risk")

    def _note_session(self, ph: Phase, now: datetime) -> None:
        """가상 매매 엔진: 매매 시간 시작과 장 마감에 그날 전략을 적어 둔다 (같은 날 리플레이와 비교하려고. execution/shadow_compare.py)."""
        if not self.interactive or self.mode != "paper" or getattr(self.s, "lane", "") or ph not in (Phase.TRADING, Phase.AFTER):
            return
        from execution.shadow_compare import note_session
        start = self.schedule.at(now, "no_entry_until")
        note_session(self.db, self.day.isoformat(), self.s.wf_pick or self._default_pick(), float(self.s.risk.capital or 0),
                     late=ph == Phase.TRADING and now > start + timedelta(minutes=10), end=ph == Phase.AFTER)

    def _compare_shadows(self) -> None:
        """자동 판단이 그날 칸을 채운 뒤: 페이퍼·후보 페이퍼를 같은 날 리플레이와 비교해 기록한다."""
        from execution import shadow_compare as sc
        who = {("cand" if e.variant == "cand" else "paper"): e for e in (getattr(self, "_shadows", None) or [])}
        if self.mode == "paper" and not self.shadow:
            who["paper"] = self
        if not who:
            return
        for r in sc.update(self.market, who, self.tuner._read()):
            self.log("info", sc.line(r, sc.summary(sc.load(self.market), r["who"])), "auto")

    def _journal_minute(self) -> None:
        """1분마다 감시 종목표와 시장 필터 상태 기록."""
        if not self.journal.enabled or self.phase in (Phase.CLOSED, Phase.AFTER):
            return
        now = self.clock.now()
        key = now.strftime("%H%M")
        if key == self._jmin:
            return
        self._jmin = key
        self.journal.write(now, "watch", items=[w.to_dict() for w in self.scanner.watch.values()],
                           held=list(self.pf.positions))
        try:
            reg = self.regime.to_dict()
        except Exception:  # noqa: BLE001
            reg = {"lock": self.regime.lock_reason}
        self.journal.write(now, "regime", **reg)

    FULL_BAR_WAIT_S = 2.5                 # 막 끝난 봉의 전체 거래량을 이만큼만 기다린다

    def _on_bar_close(self, symbol: str, bar: Candle) -> None:
        """1분봉 확정. 실시간 체결로 만든 봉의 거래량이 모자라면 토스 분봉으로 맞춘 뒤 판단한다.
        12-29 PC 기록: 미국은 실시간 체결이 전체 거래량의 15% 만 와서, 신호봉 '거래량 3배' 조건이 진짜 17번 중 0번 맞았고
        (가짜 53번) VWAP 도 0.4%p 어긋났다. 국내는 95% 가 오지만 감시를 막 시작한 1분은 중간부터라 모자란다."""
        ser = self.candles.series.get(symbol)
        if (ser is not None and ser.seeded and not self.candles._is_pre(bar.start) and callable(getattr(self.md, "full_bars", None))
                and (self._partial_ticks() or bar.start == ser.part_start)
                and (symbol in self.scanner.watch or symbol in self.pf.positions)):
            spawn(self._close_full(symbol, bar, ser))
        else:
            self._bar_closed(symbol, bar)

    def _partial_ticks(self) -> bool:
        f = getattr(self.md, "tick_volume_partial", None)
        return bool(f(self.market)) if callable(f) else False

    async def _close_full(self, symbol: str, bar: Candle, ser) -> None:
        live_v = bar.volume
        ok = False
        try:
            n = 10 if ser.full_upto is None else min(200, int((bar.start - ser.full_upto).total_seconds() // 60) + 3)
            rows = await asyncio.wait_for(self.md.full_bars(symbol, bar.start, n), self.FULL_BAR_WAIT_S)
            ok = self.candles.series.get(symbol) is ser and self.candles.fill_bars(symbol, rows, bar.start)
        except (BrokerError, asyncio.TimeoutError):
            pass
        except Exception:  # noqa: BLE001 — 거래량을 못 맞춰도 봉 처리(청산 규칙 포함)는 이어 간다
            log.warning("분봉 거래량 맞추기 오류 %s", symbol, exc_info=True)
        st = self.__dict__.setdefault("full_stats", {"day": self.day, "ok": 0, "miss": 0, "live": 0.0, "full": 0.0})
        if st["day"] != self.day:
            st.update(day=self.day, ok=0, miss=0, live=0.0, full=0.0)
        st["ok" if ok else "miss"] += 1
        if ok:
            st["live"] += live_v
            st["full"] += bar.volume
        self._bar_closed(symbol, bar)

    def _bar_closed(self, symbol: str, bar: Candle) -> None:
        if self.selected == symbol:
            self.events.publish("chart", self.chart(symbol))
        if self.journal.enabled and (symbol in self.scanner.watch or symbol in self.pf.positions):
            ser = self.candles.series.get(symbol)
            self.journal.write(self.clock.now(), "bar", s=symbol, ts=bar.start, o=bar.open, h=bar.high, l=bar.low,
                               c=bar.close, v=bar.volume, amt=bar.amount, strength=bar.strength,
                               vwap=ser.vwap if ser else None, ema9=ser.ema9 if ser else None,
                               ema20=ser.ema20 if ser else None, atr=ser.atr() if ser else None,
                               rvol=ser.rvol(self.clock.now()) if ser else None)
        pos = self.pf.positions.get(symbol)
        if pos is not None and self.s.risk.exit_on_ema9 and pos.stage == "TRAILING" and not pos.exiting:
            ser = self.candles.series.get(symbol)
            if ser is not None and ser.ema9 and bar.close < ser.ema9:
                pos.exiting = True
                spawn(self._exit(symbol, pos.qty, ExitReason.TRAILING_STOP, "1분봉 종가 EMA9 이탈"))
        if (pos is not None and getattr(self.s.risk, "exit_below_vwap", False) and not pos.exiting
                and symbol not in self.risk.hold_symbols):
            ser = self.candles.series.get(symbol)
            if ser is not None and ser.vwap and bar.close < ser.vwap:      # 추세가 깨짐 (조합 탐색 후보 'VWAP 이탈 청산')
                pos.exiting = True
                spawn(self._exit(symbol, pos.qty, ExitReason.TRAILING_STOP, "1분봉 종가 VWAP 이탈"))
        if self.phase != Phase.TRADING or symbol not in self.scanner.watch:
            return
        if self._past_entry_window() or self._outside_windows():
            return
        ser = self.candles.series.get(symbol)
        if not ser or not ser.seeded:
            return
        if symbol in self.risk.hold_symbols:          # 인버스 보유 모드는 단타 신호로 사지 않음
            return
        if self._day_gate(ser):                       # 급등주 후보: 시초 갭·전일 급등 조건 (기본은 꺼짐)
            return
        sig = self.strategy.on_bar_close(symbol, bar, ser, self.clock.now())
        if sig is not None:
            spawn(self._try_entry(sig))
        elif self.strategy.last_miss and self.interactive:
            self._note_near(symbol, self.strategy.last_miss)

    FUND_LEVELS = {"KR": [1_000_000, 3_000_000, 10_000_000], "US": [700, 1500, 3000]}

    def fund_view(self) -> dict | None:
        """운용 금액으로 오늘 후보 중 몇 종목을 1주라도 살 수 있는지, 금액을 늘리면 몇 개가 되는지 (자금 이동 안내용)."""
        st = getattr(self.scanner, "cap_stats", None) or {}
        prices = st.get("prices") or []
        if len(prices) < 5:
            return None
        from execution.risk_manager import capital_tier
        r = self.s.risk
        unit = 1.0 if self.market == "KR" else 1.0 / 1400.0

        def cap_for(c):
            if not getattr(r, "auto_scale", True):
                return min(c * r.max_weight, r.max_order_krw) / (1 + r.commission_rate)
            t = capital_tier(c, unit, r.max_positions, r.max_weight, r.risk_per_trade, r.max_order_krw)
            return min(c * t["weight"], t["max_order"]) / (1 + r.commission_rate)

        def count(c):
            cp = cap_for(c)
            return sum(1 for p in prices if p <= cp)
        cap_now = self.risk.capital
        ok = count(cap_now)
        levels = [{"capital": c, "ok": count(c)} for c in self.FUND_LEVELS[self.market] if c > cap_now * 1.2]
        return {"capital": cap_now, "cap": cap_for(cap_now), "n": len(prices), "ok": ok, "levels": levels[:3],
                "short": ok < len(prices) * 0.5, "currency": self.prof.currency}

    def _round_cap(self, v: float) -> float:
        if self.market == "KR":
            unit = 100_000 if v >= 1_000_000 else 10_000
        else:
            unit = 50 if v >= 500 else 10
        return float(int(v // unit) * unit)

    def capital_advice(self) -> dict | None:
        """운용 금액 조정 제안 (운용 금액 아래에 표시). 매매 판단에는 쓰지 않는다.
        - 살 수 있는 후보가 절반도 안 되면: 주문가능 안에서 절반 이상 살 수 있는 금액으로 올리기, 안 되면 입금·환전 안내
        - 주문가능에 여유가 있는데 운용 금액이 검증 구간(300만원·약 $2,150) 아래면: 그 구간 아래 끝까지 한 번만 올리기.
          검증 구간 안이면 쉬는 돈이 있어도 올리라고 하지 않는다. 운용 금액을 바꾼 뒤 3일 동안은 올리는 제안을 쉰다
        - 운용 금액이 주문가능보다 크면: 주문가능에 맞추기
        실거래 성적 감속 중이면 올리는 제안은 하지 않는다. '최대'(주문가능 전액)로 정해 두었으면 제안하지 않는다."""
        if self.s.risk.capital_max or self.shadow:     # 페이퍼 가상 금액은 실제 계좌와 따로라 제안하지 않는다
            return None
        bp = self.account.get("buying_power")
        live = self.mode == "live"
        cap = float(self.s.risk.capital)
        avail = self._avail_capital(bp) if bp is not None else None
        slow = self.risk.to_dict().get("slow_reason") or ""
        money = lambda v: fmt_money(self.market, v)  # noqa: E731
        upper = 30_000_000 if self.market == "KR" else 21_400
        if live and avail is not None and avail > 0 and cap > avail * 1.05:
            to = self._round_cap(avail)
            if to > 0:
                return {"kind": "over", "to": to, "title": f"운용 금액을 {money(to)}로 맞추기",
                        "why": f"운용 금액 {money(cap)}이 주문가능 {money(avail)}보다 커서 실제로는 주문가능만큼만 씁니다. 입금하거나 금액을 맞추세요"}
        f = self.fund_view()
        if slow:
            return None
        if self.cap_plan:                          # 총액 기준 계획이 있으면 그것이 우선
            return dict(self.cap_plan)
        if (live and self.market != "KR" and avail and not self.s.risk.capital_max and avail > cap * 1.05 and avail <= upper
                and avail - cap >= 20 and not (f and f["short"])
                and (self.cap_target is None or self.cap_target >= avail * 0.98)):
            # 12-09: 미국 운용 금액이 $827 로 고정돼 채운 $73 이 놀고 있었다 → '최대'면 입금·환전이 바로 반영
            return {"kind": "raise", "to": "max", "title": "운용 금액을 '최대'로 (주문가능 전액)",
                    "why": f"주문가능 {money(avail)} 중 {money(cap)}만 씁니다. '최대'로 두면 입금·환전한 돈을 바로 따라 씁니다"}
        if self.cap_target is not None:            # 계획상 지금 금액이 맞으면 다른 올리기 제안은 하지 않는다
            return None
        if f and f["short"]:
            half = (f["n"] + 1) // 2
            lvl = next((lv for lv in f["levels"] if lv["ok"] >= half), f["levels"][-1] if f["levels"] else None)
            if lvl is None:
                return None
            if not live or (avail is not None and avail >= lvl["capital"]):
                return {"kind": "raise", "to": float(lvl["capital"]), "title": f"운용 금액을 {money(lvl['capital'])}로 올리기",
                        "why": f"지금 {money(cap)}로는 오늘 후보 {f['n']}종목 중 {f['ok']}종목만 1주라도 살 수 있습니다. "
                               f"{money(lvl['capital'])}이면 {lvl['ok']}종목" + (f" (주문가능 {money(avail)})" if live else "")}
            if avail is not None and avail > cap * 1.2:
                to = self._round_cap(avail)
                return {"kind": "raise", "to": to, "title": f"운용 금액을 {money(to)}로 올리기",
                        "why": f"후보 {f['n']}종목 중 {f['ok']}종목만 살 수 있습니다. 주문가능 {money(avail)}까지 올리면 조금 나아지고, "
                               f"{money(lvl['capital'])}이 되려면 " + ("입금이 필요합니다" if self.market == "KR" else "국내 돈을 달러로 환전해야 합니다 (전체 탭 판단 참고)")}
            return {"kind": "deposit", "to": None, "title": "운용 금액이 작아 살 수 있는 종목이 적습니다",
                    "why": f"후보 {f['n']}종목 중 {f['ok']}종목만 1주라도 살 수 있습니다. {money(lvl['capital'])}이면 {lvl['ok']}종목. "
                           + ("계좌에 입금한 뒤 운용 금액을 올리세요" if self.market == "KR" else "토스 앱에서 달러를 채운 뒤 올리세요 (전체 탭에서 환전 판단 확인)")}
        lower = 3_000_000 if self.market == "KR" else 2_150
        changed = float(self.db.kv_get(f"cap_changed_at:{self.market}", 0, shared=True) or 0)
        recently = time.time() - changed < 3 * 86400
        if live and avail is not None and cap < lower and avail >= lower * 1.2 and not recently:
            n = self.db.cumulative().get("trades", 0)
            return {"kind": "raise", "to": float(lower), "title": f"운용 금액을 {money(lower)}로 올리기",
                    "why": f"주문가능 {money(avail)} 중 {money(cap)}만 단타에 씁니다. {money(lower)}~{money(upper)}가 백테스트로 검증한 규모라 "
                           f"그 아래 끝까지만 제안합니다 (실거래 {n}건). 이 금액이 되면 더 올리라고 하지 않습니다"}
        return None

    # ------------------------------------------------------------------ 지금 상황 (화면 요약)
    BLOCK_KO = {"RVOL 부족": "거래량 부족", "상한가 근접": "너무 많이 오름", "등락률 범위 밖": "등락률 범위 밖",
                "직전 급등 스파이크": "직전 급등", "시장 필터": "시장 급락 잠금"}

    def situation(self, watch: list[dict], now) -> dict:
        """봇이 지금 무엇을 하고 있는지 한눈에: 한 줄 요약, 시장, 종목을 보유·매수 대기·관망·제외로 나눈 목록, 오늘 숫자, 다음 행동."""
        r = self.risk.to_dict()
        sch = self.s.schedule
        live_watch = [w for w in watch if not w.get("stale")]
        held = [{"symbol": p.symbol, "name": p.name, "pnl_pct": p.to_dict(now).get("pnl_pct", 0.0)} for p in self.pf.positions.values()]
        held_syms = {h["symbol"] for h in held}
        ready, wait, out = [], [], {}
        for w in live_watch:
            if w["symbol"] in held_syms:
                continue
            item = {"symbol": w["symbol"], "name": w["name"], "change": w.get("change"), "flow": w.get("flow")}
            if w.get("block"):
                key = w["block"].split(":")[0].strip()
                out.setdefault(self.BLOCK_KO.get(key, key), []).append(item)
            elif (w.get("wait") or "").startswith("돌파 대기"):
                ready.append({**item, "why": w["wait"]})
            else:
                why = w.get("wait") or ("VWAP 아래" if w.get("vwap") and (w.get("price") or 0) < w["vwap"] else "조건 확인 중")
                wait.append({**item, "why": why})
        # 시장
        idx = self.regime.to_dict()
        from market_data.regime_filter import NAMES as names
        mk = " · ".join(f"{names.get(i['symbol'], i['symbol'])} {i['change'] * 100:+.1f}%" for i in idx["indices"] if i.get("price"))
        market = {"text": mk or "지수 확인 중", "locked": idx["locked"], "reason": idx["reason"],
                  "state": f"신규 매수 잠금: {idx['reason']}" if idx["locked"] else "정상 · 매수 가능"}
        inv = self._inverse_view(now) if hasattr(self, "_inverse_view") else None
        # 한 줄 요약과 다음 행동 (우선순위 순)
        ph = self.phase
        n_ready = len(ready)
        if ph in (Phase.CLOSED, Phase.AFTER, Phase.CLOSING_AUCTION):
            nxt = self.schedule.next_open(now).astimezone(self.tz)
            head, tone = f"{ph.label} · 다음 개장 {nxt.month}/{nxt.day} {nxt:%H:%M}", "idle"
            todo = "다음 개장 전 준비: 토큰 갱신, 전략 다시 고르기, 감시 종목 찾기"
        elif ph in (Phase.PREOPEN, Phase.OPENING):
            head, tone = f"{ph.label} · {sch.no_entry_until or '09:05'} 부터 매수 시작", "idle"
            todo = "장 초반 흔들림이 지나면 감시 종목에서 돌파를 찾습니다"
        elif r.get("live_lock"):
            head, tone = "실거래 잠금 · 실제로는 사지 않습니다", "warn"
            todo = "가상 매매(페이퍼)는 계속 돌며 기록을 쌓습니다. 실제 보유가 있으면 손절·익절은 그대로 합니다"
        elif r.get("manual_pause"):
            head, tone = "자동매매 꺼짐 · 신호가 나와도 사지 않습니다", "warn"
            todo = "손익 아래 '자동매매 시작'을 누르면 매수를 시작합니다 (보유 종목 손절·익절은 계속)"
        elif self.risk.kill.active:
            head, tone = "오늘 손실 한도 도달 · 신규 매수 중단", "bad"
            todo = "보유 종목만 관리하고 내일 다시 시작합니다"
        elif idx["locked"]:
            head, tone = f"시장 급락으로 신규 매수 잠금 ({idx['reason']})", "warn"
            todo = (f"잠금이 길어지면 {', '.join(inv['names'])} 매수 (하락장 대응)" if inv and inv.get("names") else "지수가 회복하면 자동으로 풀립니다")
        elif not self.s.wf_trade and not Engine._paper_ignores_hold(self):
            head, tone = "오늘은 관망 · 최근 성적이 좋은 전략이 없음 (자동 판단)", "warn"
            todo = "전략 비교는 장 마감 뒤 다시 합니다"
        elif ph in (Phase.NO_NEW_ENTRY, Phase.LIQUIDATION) or self._past_entry_window():
            head, tone = "신규 매수 마감 · 보유 종목 관리만", "idle"
            todo = f"{sch.liquidation_start} 부터 보유 종목을 모두 정리합니다"
        elif held:
            head, tone = f"{len(held)}종목 보유 중" + (f" · 매수 대기 {n_ready}종목" if n_ready else ""), "on"
            todo = "손절·익절·시간 청산 규칙대로 관리합니다" + (f", 자리가 나면 대기 종목 매수 (최대 {r.get('tier', {}).get('max_positions', '')}종목)" if n_ready else "")
        elif n_ready:
            head, tone = f"매수 대기 {n_ready}종목 · 돌파가 확인되면 삽니다", "on"
            todo = f"1분봉이 직전 고점을 거래량이 크게 늘며 넘는 양봉이 나오면 매수 ({sch.entry_cutoff} 까지)"
        elif live_watch:
            head, tone = "조건에 맞는 종목 없음 · 관망 중", "idle"
            todo = "감시 종목은 계속 바뀝니다. 거래량이 붙는 종목이 나오면 매수 대기로 올라옵니다"
        else:
            head, tone = "감시할 종목을 찾는 중", "idle"
            todo = "거래대금 상위에서 오르는 종목을 고릅니다"
            st = getattr(self.scanner, "scan_stats", None) or {}
            why = st.get("why") or {}
            if st.get("seen"):
                sc = self.s.scanner
                ok = why.get("가격·거래대금 통과", 0)
                band = f"{fmt_money(self.market, sc.min_price)}~{fmt_money(self.market, sc.max_price)}" if sc.max_price else ""
                head = "조건에 맞는 종목 없음 · 관망 중"
                todo = (f"순위 {st['seen']}종목 중 가격대{'(' + band + ')' if band else ''}·거래대금 조건을 넘은 종목 {ok}개, "
                        f"그중 {sc.change_min * 100:.0f}~{sc.change_max * 100:.0f}% 오른 종목 {max(0, ok - why.get('등락률 범위 밖', 0))}개. "
                        "오르는 종목이 나오면 바로 감시합니다")
        near = sum(self._near.values()) if self._near_day == self.day else 0
        today = {"entries": sum(self.risk.entries_today.values()), "trades": len(self.pf.trades), "near": near,
                 "pnl": r.get("pnl", 0.0)}
        return {"head": head, "tone": tone, "todo": todo, "market": market,
                "groups": {"held": held, "ready": ready, "wait": wait, "out": out}, "today": today}

    MISS_KO = {"extension": "이미 많이 오른 뒤", "volume": "거래량이 모자람", "breakout": "고점을 못 넘음", "vwap": "VWAP 아래",
               "bullish": "양봉이 아님", "cost": "움직임이 비용보다 작음"}

    def narrative(self, sit: dict, now) -> list[dict]:
        """'지금 하는 일': 프로그램이 지금 무엇을 왜 하고 있는지 문장으로 (화면 활동 패널 첫 탭). 판단에는 쓰지 않는다."""
        money = lambda v, sg=False: fmt_money(self.market, v, sg)  # noqa: E731
        r = self.risk.to_dict()
        g = sit["groups"]
        lines: list[dict] = []
        mode_ko = {"live": "실거래", "paper": "페이퍼(가상)", "demo": "데모"}.get(self.mode, self.mode)
        if getattr(self, "variant", "") == "penny":
            mode_ko = "동전주 " + ("실거래" if self.mode == "live" else "가상 매매")
        on = "" if r.get("manual_pause") else " · 자동 매매 켜짐"      # 꺼져 있으면 한 줄 요약(head)이 이미 말한다
        ph = "" if sit["head"].startswith(self.phase.label) else f" · {self.phase.label}"
        lines.append({"k": "상태", "t": f"{self.prof.label} {mode_ko}{on}{ph}. {sit['head']}."})
        # 전략과 자동 판단
        st = f"오늘 전략: {self.auto_label()}."
        tn = getattr(self.tuner, "status", "") if self.tuner is not None else ""
        if self._tune_task is not None and not self._tune_task.done():
            st += f" 지금 전략 비교 중 ({tn})." if tn else " 지금 전략 비교 중."
        elif tn:
            st += f" 마지막 자동 판단: {tn}"
        lines.append({"k": "전략", "t": st})
        # 시장
        m = sit["market"]
        open_now = self.phase in (Phase.OPENING, Phase.TRADING, Phase.NO_NEW_ENTRY, Phase.LIQUIDATION, Phase.CLOSING_AUCTION)
        mt = f"{m['text']}. " + (f"신규 매수 잠금: {m['reason']}." if m["locked"]
                                 else "시장 필터 통과, 매수 가능." if open_now else "장이 열리면 지수를 보고 판단합니다.")
        strong = self.regime.strong() if not m["locked"] else ""
        bull = sorted(self._bull())
        if strong:
            mt += " 지수가 고르게 오르는 상승장 조건입니다" + (" (지수 ETF 보유 대상)." if bull else " (지수 ETF 보유 후보는 아직 꺼져 있음).")
        if m["locked"] and self._inverse():
            mt += " 잠금이 길어지면 인버스 ETF 로 하락에 대응합니다."
        lines.append({"k": "시장", "t": mt})
        # 감시
        n = len(g["ready"]) + len(g["wait"]) + sum(len(v) for v in g["out"].values())
        if n:
            parts = []
            if g["ready"]:
                parts.append("매수 대기 " + ", ".join(f"{x['name']} ({x['why']})" for x in g["ready"][:3]))
            if g["wait"]:
                parts.append("관망 " + ", ".join(f"{x['name']} ({x['why']})" for x in g["wait"][:3])
                             + (f" 외 {len(g['wait']) - 3}" if len(g["wait"]) > 3 else ""))
            if g["out"]:
                parts.append("제외 " + ", ".join(f"{k} {len(v)}" for k, v in sorted(g["out"].items(), key=lambda kv: -len(kv[1]))))
            lines.append({"k": "감시", "t": f"{n}종목을 보고 있습니다. " + " · ".join(parts) + "."})
        elif not open_now:
            lines.append({"k": "감시", "t": "장이 열리면 거래대금 상위에서 오르는 종목을 골라 감시합니다 (화면의 목록은 지난 장 기준)."})
        else:
            lines.append({"k": "감시", "t": "감시 중인 종목이 없습니다. 거래대금 상위에서 오르는 종목을 찾습니다."})
        # 보유
        if self.pf.positions:
            ps = []
            for p in self.pf.positions.values():
                d = p.to_dict(now)
                mins = int(d.get("held_s", 0) // 60)
                kind = ("하락장 인버스" if p.symbol in self._inverse() else "상승장 지수 ETF" if p.symbol in self._bull() else "단타")
                ps.append(f"{p.name} {p.qty}주 ({kind}) {d.get('pnl_pct', 0) * 100:+.2f}%, {mins}분째, "
                          f"손절·추적 기준 {fmt_px(p.symbol, p.stop_price)}" + (" (추적 중)" if p.trail_active else ""))
            lines.append({"k": "보유", "t": "; ".join(ps) + "."})
        else:
            lines.append({"k": "보유", "t": f"없음. 최대 {r.get('tier', {}).get('max_positions', '')}종목까지 동시에 삽니다."})
        # 오늘
        t = sit["today"]
        tt = f"매수 {t['entries']}번 · 매도 완료 {t['trades']}건 · 손익 {money(t['pnl'], True)}."
        if self._near_day == self.day and self._near:
            tt += " 조건 하나가 모자라 사지 않은 봉 " + ", ".join(f"{self.MISS_KO.get(k, k)} {v}" for k, v in
                                                     sorted(self._near.items(), key=lambda kv: -kv[1])) + "."
        lines.append({"k": "오늘", "t": tt})
        # 재료
        if self.intel is not None:
            lines.append({"k": "재료", "t": self.intel.story()})
        # 운용 금액
        tier = r.get("tier") or {}
        cap = f"운용 금액 {money(self.risk.capital)}" + (f" · {tier.get('name', '')} 구간, 종목당 최대 {tier.get('weight', 0) * 100:.0f}%" if tier else "")
        a = self.capital_advice()
        if a:
            cap += f". 제안: {a['title']}"
        lines.append({"k": "자금", "t": cap + "."})
        # 다음
        nx = sit["todo"]
        if self.phase == Phase.TRADING:
            cut, liq = self.schedule.at(now, "entry_cutoff"), self.schedule.at(now, "liquidation_start")
            nx += f". {cut:%H:%M} 신규 매수 마감, {liq:%H:%M} 부터 보유 정리" + (" (오늘은 일찍 닫는 날)" if self.schedule.close_t < self.schedule.base_close else "")
        lines.append({"k": "다음", "t": nx + "."})
        # 주의
        warn = []
        if r.get("slow_reason"):
            warn.append(f"성적 감속 중 ({r['slow_reason']}) → 매수 수량을 줄입니다")
        if self.risk.kill.active:
            warn.append("오늘 손실 한도에 닿아 신규 매수 중단")
        for k, v in (self.__dict__.get("_fails") or {}).items():
            if v >= 3:
                warn.append(f"{k} 작업이 {v}번 연속 실패")
        if self.account.get("error"):
            warn.append(f"계좌 조회 오류 ({self.account['error']})")
        if warn:
            lines.append({"k": "주의", "t": " · ".join(warn) + ".", "warn": True})
        return lines


    # ------------------------------------------------------------------ 수급 (외국인·기관·프로그램 순매수, 국내만)
    # 지금은 '기록과 표시'만 한다. 매매 판단에 넣기 전에 실거래 신호 30건 이상에서 효과를 확인한다 (research/daily/README.md).
    def _flow_ok(self) -> bool:
        return self.market == "KR" and isinstance(self.md, TossClient) and hasattr(self.md, "get_flow")

    async def _flow_get(self, sym: str, max_age: float = 120.0) -> dict | None:
        if not self._flow_ok():
            return None
        t, v = self._flows.get(sym, (0.0, None))
        if time.monotonic() - t < max_age:
            return v
        try:
            v = await self.md.get_flow(sym)
        except Exception as e:  # noqa: BLE001
            log.debug("수급 조회 실패 %s: %r", sym, e)
            v = None
        if v:
            ser = self.candles.series.get(sym)
            vol = getattr(ser, "cum_vol", 0) if ser else 0
            fi = (v.get("foreigner") or 0.0) + (v.get("institution") or 0.0)
            v = {**v, "fi": fi, "vol": vol, "fi_ratio": round(fi / vol, 4) if vol else None,
                 "prog_ratio": round(v["program"] / vol, 4) if vol and v.get("program") is not None else None}
        self._flows[sym] = (time.monotonic(), v)
        return v

    async def _flow_refresh(self) -> None:
        """감시 종목의 수급(국내)과 최우선 호가를 2분마다 기록한다 (화면 표시 + 나중에 필터를 리플레이로 검증할 자료).
        매매 판단에는 쓰지 않는다. 주문보다 낮은 우선순위로 조회해 실시간 매매를 방해하지 않는다."""
        if self.phase not in (Phase.TRADING, Phase.NO_NEW_ENTRY):
            return
        if self.clock.monotonic() < self._flow_at:
            return
        self._flow_at = self.clock.monotonic() + SNAP_EVERY_S
        items = list(self.scanner.watch.values())
        syms = [w.symbol for w in items if not w.blocked][:6] + list(self.pf.positions)   # 화면 표시용 (먼저)
        syms += [w.symbol for w in items]                                                   # 기록용 (감시 전체)
        book_fn = getattr(self.md, "get_orderbook", None)
        now = self.clock.now()
        for sym in list(dict.fromkeys(syms))[:SNAP_MAX]:
            if self._stopping:
                return
            flow = await self._flow_get(sym, 110) if self._flow_ok() else None
            book = None
            if book_fn is not None:
                try:
                    book = await book_fn(sym)
                except Exception as e:  # noqa: BLE001
                    log.debug("호가 기록 실패 %s: %r", sym, e)
            w = self.scanner.watch.get(sym)
            rec = {"s": sym, "px": self.last_price(sym), "chg": getattr(w, "change", None), "rvol": getattr(w, "rvol", None),
                   "block": getattr(w, "blocked", "") or ""}
            if flow:
                rec.update({k: flow.get(k) for k in ("foreigner", "institution", "program", "fi_ratio", "prog_ratio")})
            i5 = self.inst5(sym) if self.market == "KR" else None      # 기관 5일 순매수 (나중에 효과 검증용 기록)
            if i5 is not None:
                rec["inst5"] = i5
            if book and book.get("ask") and book.get("bid"):
                mid = (book["ask"] + book["bid"]) / 2
                av, bv = book.get("ask_vol") or 0, book.get("bid_vol") or 0
                rec.update({"spread_bp": round((book["ask"] - book["bid"]) / mid * 1e4, 2) if mid else None,
                            "ask_vol": av, "bid_vol": bv,
                            "imb": round((bv - av) / (bv + av), 3) if av + bv else None})
            if flow or book:
                self.journal.write(now, "snap", **rec)

    def _flow_view(self, sym: str) -> dict | None:
        t, v = self._flows.get(sym, (0.0, None))
        if not v or time.monotonic() - t > 600:
            return None
        return {k: v.get(k) for k in ("foreigner", "institution", "program", "fi", "fi_ratio", "prog_ratio")}

    def _note_near(self, symbol: str, m: dict) -> None:
        """조건 하나만 모자라 사지 않은 봉: 일지에 남기고 오늘 건수를 센다 (매일 점검이 필터가 너무 빡빡한지 볼 근거)."""
        now = self.clock.now()
        if self._near_day != self.day:
            self._near_day, self._near = self.day, {}
        k = m["miss"]
        self._near[k] = self._near.get(k, 0) + 1
        name = self.scanner.name(symbol)
        self._near_last = [{"t": now.isoformat(), "s": symbol, "name": name, "miss": k,
                            "ko": getattr(self.strategy, "MISS_KO", {}).get(k, k), "vol_x": m.get("vol_x")}] + self._near_last[:9]
        self.journal.write(now, "near", s=symbol, name=name, **m, block=self.scanner.entry_block_reason(symbol, now)
                           or (f"시장 필터: {self.regime.lock_reason}" if self.regime.locked else ""))

    def _rank_block(self, sym: str) -> str:
        """필터를 통과한 감시 종목 중 거래대금 순위 N위 밖이면 진입 보류 (주도주 집중)."""
        n = self.s.strategy.max_turnover_rank
        if n <= 0:
            return ""
        ok = sorted((w for w in self.scanner.watch.values() if not w.blocked), key=lambda w: -w.amount)
        top = {w.symbol for w in ok[:n]}
        return "" if sym in top else f"거래대금 상위 {n}위 밖"

    # ------------------------------------------------------------------ 하락장 인버스 ETF
    def _inverse(self) -> set:
        return set(self.s.regime.inverse_symbols or [])

    def _bull(self) -> set:
        return set(self.s.regime.bull_symbols or [])

    def _sync_inverse(self) -> None:
        inv = set(self.s.regime.inverse_symbols or [])
        bull = self._bull()
        self.risk.hold_symbols = (inv if self.s.regime.inverse_mode == "hold" else set()) | bull
        if self.market == "KR":
            self.s.risk.tax_exempt.update(inv | bull)   # 국내 ETF 는 매도 거래세 없음

    async def _bull_hold_tick(self) -> None:
        """상승장 대응: 강세가 bull_wait_min 분 이어지면 지수 ETF 를 사서 보유. 강세가 꺾이거나 시장 잠금이면 정리."""
        r = self.s.regime
        bull = list(r.bull_symbols or [])
        if not bull:
            return
        now = self.clock.now()
        why = self.regime.strong()
        if not why:
            self._strong_since = None
            if r.bull_exit_on_weak or self.regime.locked:
                for sym in [s for s in bull if s in self.pf.positions]:
                    p = self.pf.positions[sym]
                    if not p.exiting:
                        p.exiting = True
                        await self._exit(sym, p.qty, ExitReason.REGIME_EXIT,
                                         "시장 급락: 지수 ETF 정리" if self.regime.locked else "강세 꺾임: 지수 ETF 정리")
            return
        self._strong_since = self._strong_since or now
        if (now - self._strong_since).total_seconds() < r.bull_wait_min * 60 or self.phase != Phase.TRADING:
            return
        if self._past_entry_window() or self.risk.manual_pause or self.risk.kill.active or self.risk.locked():
            return
        if any(s in self.pf.positions or self.om.active_order(s) is not None for s in bull):
            return
        if self._bull_try_at and (now - self._bull_try_at).total_seconds() < 60:
            return
        self._bull_try_at = now
        sym = bull[0]
        ser = self.candles.series.get(sym)
        px = self.last_price(sym)
        atr = ser.atr(14) if ser is not None and ser.seeded else None
        if not px or not atr:
            return
        sig = EntrySignal(sym, px, px - r.bull_trail_atr * atr, f"상승장 대응 지수 ETF (강세 {r.bull_wait_min}분 이상: {why})", 0.0, atr)
        await self._try_entry(sig)

    async def _inverse_hold_tick(self) -> None:
        """hold 모드: 시장 필터 잠금이 일정 시간 이어지면 인버스 ETF 를 사서 잠금 동안 보유."""
        r = self.s.regime
        inv = list(r.inverse_symbols or [])
        if not inv or r.inverse_mode != "hold":
            return
        now = self.clock.now()
        if not self.regime.locked:
            self._lock_since = None
            return
        self._lock_since = self._lock_since or now
        if (now - self._lock_since).total_seconds() < r.inverse_wait_min * 60 or self.phase != Phase.TRADING:
            return
        if self._past_entry_window() or self.risk.manual_pause or self.risk.kill.active or self.risk.locked():
            return
        if any(s in self.pf.positions or self.om.active_order(s) is not None for s in inv):
            return
        if self._inv_try_at and (now - self._inv_try_at).total_seconds() < 60:
            return
        if r.inverse_cooldown_min:                       # 방금 판 인버스를 곧바로 다시 사지 않게 (휩쏘 방지)
            last = max((t.exit_time for t in self.pf.trades if t.symbol in inv), default=None)
            if last is not None and (now - last).total_seconds() < r.inverse_cooldown_min * 60:
                return
        if r.inverse_min_drop:                           # 지수가 실제로 내린 날만 (20이평 아래에 잠깐 머문 정도로는 사지 않음)
            ch = [i.change for i in self.regime.indices.values() if i.price]
            if not ch or min(ch) > -r.inverse_min_drop:
                return
        sym = self._pick_inverse(inv)
        ser = self.candles.series.get(sym)
        px = self.last_price(sym)
        atr = ser.atr(14) if ser is not None and ser.seeded else None
        if not px or not atr:
            return
        ext = float(getattr(r, "inverse_max_vwap_ext", 0.0) or 0.0)
        if ext > 0 and ser is not None and ser.vwap and px > ser.vwap * (1 + ext):
            return                                   # 이미 많이 오른 뒤라 VWAP 근처로 눌릴 때까지 기다림
        if self._inv_guard_block(sym):                 # 실전 성적 보호로 멈춤 (페이퍼만 계속)
            return
        self._inv_try_at = now
        sig = EntrySignal(sym, px, px - r.inverse_trail_atr * atr,
                          f"하락장 대응 인버스 (시장 필터 {r.inverse_wait_min}분 이상 잠금: {self.regime.lock_reason})", 0.0, atr)
        await self._try_entry(sig)

    # ------------------------------------------------------------------ 인버스 실전 성적 보호 (12-14)
    # 12-08~12-14 실거래 인버스 12회 중 3회만 이익 (-43,438원), 같은 날 실시간 페이퍼도 10회 중 4회 (-33,061원).
    # 리플레이(1분봉)는 같은 기간 이익 쪽으로 봤다 → 실전에서 계속 지면 실거래 인버스를 멈추고 페이퍼로만 확인,
    # 페이퍼 인버스가 멈춘 뒤 4회 이상·합계 이익이 나면 다시 산다.
    INV_GUARD_N, INV_GUARD_MIN, INV_GUARD_WIN, INV_RESUME_N = 8, 6, 0.4, 4

    def inv_guard(self) -> dict:
        now_m = time.monotonic()
        c = self.__dict__.get("_inv_guard_cache")
        if c and now_m - c[0] < 60:
            return c[1]
        st = {"paused": False}
        inv = tuple(self._inverse())
        if self.mode == "live" and not self.shadow and inv:
            q = ",".join("?" * len(inv))
            live = self.db._query(f"SELECT net, exit_time FROM trades WHERE mode='live' AND symbol IN ({q}) "
                                  f"ORDER BY exit_time DESC LIMIT ?", (*inv, self.INV_GUARD_N))
            if len(live) >= self.INV_GUARD_MIN:
                net = sum(float(r["net"] or 0) for r in live)
                win = sum(1 for r in live if float(r["net"] or 0) > 0) / len(live)
                if net < 0 and win < self.INV_GUARD_WIN:
                    since = str(live[0]["exit_time"])
                    pap = self.db._query(f"SELECT net FROM trades WHERE mode='paper' AND symbol IN ({q}) AND exit_time > ?",
                                         (*inv, since))
                    pn = sum(float(r["net"] or 0) for r in pap)
                    ok = len(pap) >= self.INV_RESUME_N and pn > 0
                    st = {"paused": not ok, "n": len(live), "net": net, "win": win, "since": since,
                          "paper_n": len(pap), "paper_net": pn}
        prev = (c[1] if c else {}).get("paused")
        self.__dict__["_inv_guard_cache"] = (now_m, st)
        if prev is not None and prev != st["paused"] or (prev is None and st["paused"]):
            if st["paused"]:
                msg = (f"인버스 실거래 멈춤: 최근 실거래 인버스 {st['n']}회 {fmt_money(self.market, st['net'], signed=True)} "
                       f"(이긴 비율 {st['win'] * 100:.0f}%). 페이퍼로만 계속 보고, 멈춘 뒤 페이퍼 인버스가 "
                       f"{self.INV_RESUME_N}회 이상 합계 이익이면 다시 삽니다")
                self._alert("GUARD", f"[{self.prof.label}] {msg}")
            elif prev:
                self._alert("GUARD", f"[{self.prof.label}] 인버스 실거래 다시 시작: 멈춘 뒤 페이퍼 인버스 "
                                     f"{st.get('paper_n', 0)}회 {fmt_money(self.market, st.get('paper_net', 0), signed=True)}")
        return st

    def _inv_guard_block(self, sym: str) -> str:
        if sym not in self._inverse() or self.mode != "live" or self.shadow:
            return ""
        g = self.inv_guard()
        if not g.get("paused"):
            return ""
        return (f"인버스 실전 성적 보호 (최근 실거래 {g['n']}회 {fmt_money(self.market, g['net'], signed=True)}, "
                f"페이퍼 확인 {g['paper_n']}/{self.INV_RESUME_N}회)")

    INVERSE_INDEX = {"114800": "KOSPI", "251340": "KOSDAQ"}     # 인버스 ETF → 따라가는 지수

    def _pick_inverse(self, inv: list) -> str:
        """weakest: 그 순간 더 많이 내린 지수의 인버스 (12-10 코스닥 인버스 후보). 지수 값을 모르면 첫 번째."""
        if getattr(self.s.regime, "inverse_pick", "first") != "weakest" or len(inv) < 2:
            return inv[0]
        best, low = inv[0], None
        for s in inv:
            st = self.regime.indices.get(self.INVERSE_INDEX.get(s, ""))
            if st is None or not st.price:
                continue
            if low is None or st.change < low:
                best, low = s, st.change
        return best

    def _inverse_view(self, now) -> dict | None:
        r = self.s.regime
        inv = list(r.inverse_symbols or [])
        if not inv:
            return None
        held = [s for s in inv if s in self.pf.positions]
        wait_left = 0
        if r.inverse_mode == "hold" and self.regime.locked and self._lock_since:
            wait_left = max(0, int(r.inverse_wait_min * 60 - (now - self._lock_since).total_seconds()))
        return {"symbols": inv, "names": [self.scanner.name(s) for s in inv], "mode": r.inverse_mode,
                "held": held, "wait_s": wait_left, "wait_min": r.inverse_wait_min,
                "guard": self._inv_guard_block(inv[0]) if self.mode == "live" and not self.shadow else ""}

    def _forced_watch(self) -> list:
        inv, bull = self._inverse(), self._bull()
        out = sorted(inv) if (inv and self.regime.locked) else [s for s in inv if s in self.pf.positions]
        out += sorted(bull) if (bull and self.regime.strong()) else [s for s in bull if s in self.pf.positions]
        return out

    MISSED_MAX_PER_DAY = 6

    def _missed_alert(self, sym: str, name: str, px: float, block: str, feats: dict | None) -> None:
        """실거래에서 매수 신호가 조건에 막히면 텔레그램 한 줄 (하루 최대 6통, 같은 종목 30분에 한 번).
        왜 안 샀는지 그때그때 보이게. 사용자가 정지한 동안·페이퍼는 보내지 않는다."""
        if self.shadow or self.mode != "live" or not self.interactive or not self.s.notify.missed_alerts:
            return
        if block.startswith("정지됨") or self.risk.manual_pause or self.risk.locked():
            return
        st = getattr(self, "_missed_st", None)
        if st is None or st["day"] != self.day:
            st = self._missed_st = {"day": self.day, "n": 0, "last": {}}
        now = self.clock.monotonic()
        if st["n"] >= self.MISSED_MAX_PER_DAY or now - st["last"].get(sym, -1e9) < 1800:
            return
        st["n"] += 1
        st["last"][sym] = now
        why = block
        rv = (feats or {}).get("rvol")
        if block.startswith("RVOL") and rv is not None:
            why = f"거래량 부족 (평소 같은 시각의 {rv:.1f}배, 기준 {self.s.scanner.min_rvol:g}배)"
        elif block.startswith("시장 필터"):
            why = block.replace("시장 필터:", "시장 잠금:")
        tail = f" · 오늘 {st['n']}/{self.MISSED_MAX_PER_DAY}번째" + (" (오늘은 여기까지 알림)" if st["n"] == self.MISSED_MAX_PER_DAY else "")
        self.notifier.fire("MISSED", f"[{self.prof.label}] 매수 신호 보류: {name} {fmt_px(sym, px)}\n이유: {why}{tail}", throttle_s=0)

    def _past_entry_window(self) -> bool:
        wend = self.s.strategy.entry_window_end
        if not wend:
            return False
        h, m = (int(x) for x in wend.split(":"))
        now = self.clock.now().astimezone(self.tz)
        return now.hour * 60 + now.minute >= h * 60 + m

    def _outside_windows(self) -> bool:
        """매수 시간대(trading_windows) 밖인가. 12-09 전에는 눌림 재돌파 전략 안에서만 봐서, 돌파 전략에 '오전만'을 줘도
        종일 샀다 (후보 '오전만·오후만'이 지금 1등과 똑같이 계산됨). 눌림 재돌파는 패턴을 계속 쫓아야 해서 전략 안에서 본다."""
        w = self.s.strategy.trading_windows
        if not w or self.s.strategy.name == "pullback":
            return False
        from strategy.pullback import in_windows
        return not in_windows(self.clock.now().astimezone(self.tz), w)

    def _day_gate(self, ser) -> str:
        st = self.s.strategy
        if st.inst_buy5:
            why = self._inst_gate(ser.symbol)
            if why:
                return why
        if not (st.min_gap_pct > 0 or st.prev_day_min_change > 0 or st.max_gap_pct < 1.0):
            return ""
        return ser.day_gate(self.clock.now(), self.s.profile.open_hm, st.min_gap_pct, st.prev_day_min_change, st.max_gap_pct)

    # ------------------------------------------------------------------ 기관 5일 순매수 (12-14 사용자 기준)
    def inst5(self, sym: str) -> float | None:
        """오늘을 뺀 최근 5거래일 기관 순매수 합 (주). 모르면 None. 리플레이는 데이터셋 기록, 실전은 하루 한 번 받아 둔 값."""
        d0 = getattr(self, "day", None)
        day = (d0 or self.clock.now().date()).isoformat()
        ds_obj = getattr(self.md, "ds", None)
        if ds_obj is not None:                        # 리플레이: 데이터셋에 받아 둔 기록 (없으면 모름)
            rows = (getattr(ds_obj, "investor", None) or {}).get(sym) or {}
        else:
            cache, wait = self.__dict__.setdefault("_inst", {}), self.__dict__.setdefault("_inst_wait", set())
            got = cache.get(sym)
            if got is None or got[0] != day:
                if self._flow_ok() and hasattr(self.md, "get_investor_history") and sym not in wait:
                    wait.add(sym)
                    spawn(self._inst_fetch(sym, day))
                return None
            rows = got[1]
        past = sorted(d for d in rows if d < day and "inst" in rows[d])[-5:]
        if len(past) < 3:
            return None
        return sum(rows[d]["inst"] for d in past)

    async def _inst_fetch(self, sym: str, day: str) -> None:
        try:
            rows = await self.md.get_investor_history(sym, 8)
        except Exception as e:  # noqa: BLE001
            log.debug("기관 순매수 조회 실패 %s: %r", sym, e)
            rows = {}
        finally:
            self._inst_wait.discard(sym)
        self._inst[sym] = (day, rows)

    def _inst_gate(self, sym: str) -> str:
        if self.market != "KR" or sym in self._inverse():
            return ""
        v = self.inst5(sym)
        if v is None:
            return "기관 수급 확인 전"
        return "" if v > 0 else "기관 5일 순매도"

    async def _try_entry(self, sig: EntrySignal) -> None:
        sym = sig.symbol
        now = self.clock.now()
        name = self.scanner.name(sym)
        inv = sym in self._inverse()
        if inv:   # 인버스 ETF 는 시장 필터가 잠긴(하락장) 동안에만 산다
            regime_block = "" if self.regime.locked else "인버스는 하락장(시장 필터 잠금)에서만 매수"
        elif sym in self._bull():   # 상승장 지수 ETF 는 강세일 때만
            inv = True                                   # 순위 제한도 받지 않음
            regime_block = "" if self.regime.strong() else "지수 ETF 는 상승장(강세)에서만 매수"
        else:
            regime_block = f"시장 필터: {self.regime.lock_reason}" if self.regime.locked else ""
        # 12-29: 실거래 잠금·관망 중에는 '거래량 부족'처럼 원래 안 살 신호까지 모두 '실거래 잠금'으로 적혀, 놓친 신호 통계와 주간 AI 진단이
        # 잠금 탓으로 잘못 읽었다 (12-24: 5건 모두 RVOL 1.8 이하). 신호 자체의 까닭을 먼저 보고, 그것이 없을 때만 잠금·관망을 적는다
        active = self.om.active_order(sym) is not None
        block = (self.risk.entry_block(sym, self.phase, active, skip_hold=True)
                 or self.scanner.entry_block_reason(sym, now)
                 or ("" if inv else self._rank_block(sym))
                 or regime_block
                 or self.regime.symbol_blocked(sym)
                 or self._lane_block(sym)
                 or self._inv_guard_block(sym))
        if not block:
            await self.scanner.refresh_warnings(sym, force=True)
            block = self.scanner.entry_block_reason(sym, self.clock.now())
        if not block:                                         # 마지막에 잠금·관망까지 다시 (여기를 지나야만 산다)
            block = self.risk.entry_block(sym, self.phase, self.om.active_order(sym) is not None)
        payload = {"ts": now.isoformat(), "symbol": sym, "name": name, "price": sig.price, "reason": sig.reason,
                   "blocked": block}
        feats = self._features(sym)
        if self._flow_ok():                                   # 신호 때 수급을 함께 남긴다 (2초 안에 못 받으면 생략)
            try:
                feats["flow"] = await asyncio.wait_for(self._flow_get(sym, 60), 2.0)
            except (asyncio.TimeoutError, Exception):  # noqa: BLE001
                feats["flow"] = None
        self.journal.write(now, "signal", s=sym, name=name, px=sig.price, why=sig.reason, block=block,
                           stop_hint=sig.stop_hint, f=feats)
        self.events.publish("signal", payload)
        self.db.log_signal(now, sym, "ENTRY_SIGNAL", sig.price, payload)
        if block:
            self.log("info", f"{name} 진입 신호 보류 — {block}", "signal")
            self._missed_alert(sym, name, sig.price, block, feats)
            return
        try:
            bp = await self.trading.get_buying_power(market=self.market)
        except BrokerError as e:
            self.log("warn", f"매수가능금액 조회 실패: {e.code}")
            return
        if self.mode == "live":
            bp = max(0.0, bp - float(self.cash_reserve() or 0.0) - float(self.trend_reserve() or 0.0))   # 동전주·중기 추세 몫은 남겨 둔다
        sec = self.scanner.security_type(sym)
        stop = self.risk.initial_stop(sig, sig.price, sec)
        if sym in self.risk.hold_symbols and sig.stop_hint:
            stop = float(round_to_tick(sig.stop_hint, "down", sec))     # 인버스 보유: ATR×k 스톱
        g = self.s.regime
        is_inv = sym in (g.inverse_symbols or [])
        w = float(getattr(g, "inverse_weight", 0.0) or 0.0) if is_inv else 0.0
        rk = float(getattr(g, "inverse_risk", 0.0) or 0.0) if is_inv else 0.0
        qty = self.risk.size(sig.price, stop, bp, weight=w or None, risk=rk or None)
        if qty < 1:
            why0 = getattr(self.risk, 'last_size_why', '') or '자금/리스크 한도'
            self.log("info", f"{name} 진입 수량 0: {why0}", "signal")
            self.journal.write(now, "signal", s=sym, name=name, px=sig.price, why=sig.reason, block=f"수량 0: {why0}",
                               stop_hint=sig.stop_hint, qty0=True)
            self._missed_alert(sym, name, sig.price, f"매수 수량 0 ({why0})", feats)
            return
        self._entry_meta[sym] = {**feats, "sig_px": sig.price, "why": sig.reason, "stop": stop, "qty": qty}
        self.log("info", f"{name} 진입 신호 — {sig.reason}, {qty}주, 손절 {fmt_px(sym, stop)}", "signal")
        await self.om.submit_entry(sig, qty, stop)

    def _lane_block(self, sym: str) -> str:
        """같은 계좌를 쓰는 두 실거래 엔진(메인 단타 ↔ 동전주 탭)이 같은 종목을 잡지 않게."""
        if self.mode != "live" or not isinstance(self.trading, TossClient):
            return ""
        from execution.claims import MAIN, claims
        c = claims()
        if self.lane_live:
            peer = self.peer
            if peer is not None and (sym in peer.pf.positions or peer.om.active_order(sym) is not None):
                return "메인 단타가 거래 중인 종목"
            if not c.claim(self.claim_owner, self.market, sym):
                return "다른 탭이 거래 중인 종목"
            self._claim_grace[sym] = self.clock.monotonic()       # 주문 전에 표시 (첫 체결 알림부터 이 엔진으로)
            return ""
        o = c.owner(self.market, sym)
        return "동전주 탭이 거래 중인 종목" if o and o != MAIN else ""

    def _claim_sync(self) -> None:
        """보유·미체결 종목만 표시로 남긴다 (매수 신호 직후 30초는 주문 준비 중일 수 있어 유지)."""
        if not self.lane_live:
            return
        from execution.claims import claims
        now = self.clock.monotonic()
        self._claim_grace = {k: t for k, t in self._claim_grace.items() if now - t < 30}
        keep = set(self.pf.positions) | {o.symbol for o in self.om.active_orders()} | set(self._claim_grace)
        claims().set(self.claim_owner, self.market, keep)

    def _on_conditional(self, data: dict) -> None:
        co = data.get("conditionalOrder") or {}
        ev = data.get("event")
        sym = co.get("symbol", "")
        if ev in ("ORDERED", "ORDERING"):
            tid = (co.get("first") or {}).get("triggeredOrderId") or (co.get("second") or {}).get("triggeredOrderId")
            self.log("warn", f"{self.scanner.name(sym)} 서버측 비상 손절 조건 충족", "alert")
            if tid:
                self.om.attach_conditional_trigger(tid, sym)
            self._cat_ids.pop(sym, None)
            p = self.pf.positions.get(sym)
            if p:
                p.catastrophe_id = None

    async def _on_ws_reconnected(self) -> None:
        why = getattr(self.md, "last_drop", "")
        self.log("warn", "WebSocket 재연결 — 구독 재등록 및 주문 상태 재동기화" + (f" (까닭: {why})" if why else ""), "ws")
        for ser in list(self.candles.series.values()):       # 끊긴 동안의 체결은 못 받았다 → 이번 봉이 끝날 때 토스 분봉으로 채운다
            ser.mark_gap(self.clock.now())
        for o in self.om.active_orders():
            await self.om._refresh(o)
        await self.rec.run()

    async def _on_watch_changed(self, subs: list[str]) -> None:
        await self._set_subs(subs)

    async def _set_subs(self, subs: list[str]) -> None:
        if self.shadow:
            self.md.set_follower_subs(self._tap, subs)
        else:
            await self.md.set_tick_subscriptions(subs, market=self.market)

    def _notify_fill(self, o, t=None) -> None:
        """실거래 단타 체결을 텔레그램으로 (주문 하나가 끝날 때 한 번: 나눠 체결돼도 합쳐서)."""
        if self.mode != "live" or self.shadow or not getattr(self, "interactive", True):
            return
        sym, q, px = o.symbol, int(o.filled_qty), float(o.avg_fill_price or 0.0)
        name = self.scanner.name(sym)
        inv = " (인버스)" if sym in self._inverse() else ""
        if o.purpose == Purpose.ENTRY:
            text = (f"[{self.prof.label}] 매수 체결: {name}{inv}\n{q:,}주 · {fmt_px(sym, px)} · "
                    f"{fmt_money(self.market, q * px)}")
        else:
            why = o.exit_reason.value if o.exit_reason else ""
            if t is not None:
                pct = (t.exit_price / t.entry_price - 1) * 100 if t.entry_price else 0.0
                tail = f"\n손익 {fmt_money(self.market, t.net_pnl, signed=True)} ({pct:+.2f}%, 비용 포함)"
            else:
                tail = ""
            text = (f"[{self.prof.label}] 매도 체결: {name}{inv}\n{q:,}주 · {fmt_px(sym, px)}"
                    + (f" · {why}" if why else "") + tail)
        self.notifier.fire("FILL", text, 0)

    def _on_position_closed(self, symbol: str) -> None:
        self._schedule_cat_sync(symbol)
        if not self.risk.kill.active and symbol in self.scanner.held:
            self.scanner.held.discard(symbol)

    # ------------------------------------------------------------------ 서버측 비상 손절
    def _schedule_cat_sync(self, symbol: str) -> None:
        self.scanner.held = set(self.pf.positions)
        t = self._cat_tasks.get(symbol)
        if t and not t.done():
            return
        self._cat_tasks[symbol] = asyncio.ensure_future(self._sync_catastrophe(symbol))

    async def _sync_catastrophe(self, symbol: str) -> None:
        await asyncio.sleep(0.6)  # 연속 체결 이벤트 묶기
        if not self.s.risk.catastrophe_stop or (self.shadow and not getattr(self, "lane_live", False)):
            return                # 12-09: 후보 페이퍼가 1주씩 체결될 때마다 '서버측 비상 손절 등록' (가상 매매라 필요 없음)
        p = self.pf.positions.get(symbol)
        if self.om.active_order(symbol) and (not p or self.om.active_order(symbol).purpose == Purpose.ENTRY):
            # 진입 체결 진행 중이면 끝난 뒤 다시
            await asyncio.sleep(1.0)
            p = self.pf.positions.get(symbol)
        cur = self._cat_ids.get(symbol)
        want_qty = p.qty if p else 0
        trigger = float(round_to_tick(p.avg_price * (1 - self.s.risk.catastrophe_stop_pct), "down",
                                      self.scanner.security_type(symbol))) if p else 0.0
        if cur and (want_qty == 0 or cur[1] != want_qty):
            try:
                await self.trading.cancel_conditional(cur[0])
            except BrokerError as e:
                if e.code not in ("conditional-order-not-found",):
                    self.log("warn", f"{self.scanner.name(symbol)} 비상 손절 취소 실패: {e.code}")
            self._cat_ids.pop(symbol, None)
            if p:
                p.catastrophe_id = None
            cur = None
        if p and want_qty > 0 and cur is None and not p.exiting:
            try:
                cid = await self.trading.place_stop_conditional(
                    new_client_id("cs"), symbol, want_qty, trigger,
                    (self.clock.now().date() + timedelta(days=1)).isoformat())
                self._cat_ids[symbol] = (cid, want_qty, trigger)
                p.catastrophe_id = cid
                self.log("info", f"{p.name} 서버측 비상 손절 등록 {fmt_px(symbol, trigger)} ({want_qty}주)")
            except BrokerError as e:
                self.log("warn", f"{p.name} 비상 손절 등록 실패: {e.code}")

    # ------------------------------------------------------------------ 루프
    async def _scheduler_loop(self) -> None:
        while True:
            try:
                await self._tick_schedule()
            except Exception as e:
                log.exception("scheduler: %r", e)
            await asyncio.sleep(0.5 / max(1.0, self.clock.speed) if self.mode == "demo" else 0.5)

    async def _tick_schedule(self) -> None:
        now = self.clock.now()
        if now.date() != self.day:
            self._new_day(now)
        ph = self.schedule.phase(now)
        self._journal_minute()
        if ph != self.phase:
            self.journal.write(now, "phase", frm=self.phase.value, to=ph.value)
            prev, self.phase = self.phase, ph
            self.log("info", f"장 상태: {ph.label}", "schedule")
            self.events.publish("phase", {"phase": ph.value, "label": ph.label})
            if ph in (Phase.PREOPEN, Phase.OPENING, Phase.TRADING) and self._tune_task is not None and not self._tune_task.done():
                # 장 직전까지 전략 비교가 안 끝났으면 멈춘다: 결과는 개장 전 준비 때만 적용되고,
                # 계속 돌리면 장중 실시간 매매와 토스 API 를 나눠 쓰게 된다. 중간 결과는 남아 장 마감 뒤 이어서 계산
                self._tune_task.cancel()
                self._tune_wait = "장 마감 뒤 이어서"
                if self.tuner is not None:
                    self.tuner.status = "장이 열려 전략 비교를 멈췄습니다 (장 마감 뒤 이어서 계산, 오늘은 기존 전략)"
                self.log("info", "개장이 가까워 전략 비교를 멈춥니다. 오늘은 기존 전략으로 매매하고 장 마감 뒤 이어서 계산합니다", "auto")
            if ph == Phase.PREOPEN and prev == Phase.CLOSED:
                await self._preopen_tasks()
            self._guard("가상 매매 하루 표시", lambda: self._note_session(ph, now))
            until = None
            if ph in (Phase.OPENING, Phase.TRADING) and self.om.protect_until is None and self.s.execution.open_protect_min > 0:
                # 개장 시각 기준 (중간에 프로그램을 켜도 남은 보호 시간만큼)
                until = datetime.combine(now.date(), self.schedule.open_t, tzinfo=now.tzinfo) \
                    + timedelta(minutes=self.s.execution.open_protect_min)
            if until is not None and until > now:
                self.om.protect_until = until
                self.log("info", f"개장 직후 체결 보호 {self.s.execution.open_protect_min}분: 호가 기준 절반, "
                                 "급하지 않은 청산은 지정가로 (손절은 그대로)", "risk")
            if ph in (Phase.LIQUIDATION, Phase.CLOSING_AUCTION) and not self._liq_started:
                await self._start_liquidation()
        self.candles.on_timer(now)
        # 장 마감 청산 데드라인: 남은 물량 시장가 강제
        if self.phase == Phase.LIQUIDATION and not self._deadline_forced and \
                now >= self.schedule.at(now, "liquidation_deadline"):
            self._deadline_forced = True
            for sym, p in list(self.pf.positions.items()):
                await self.om.submit_exit(sym, p.qty, ExitReason.MARKET_CLOSE)
        if self.phase in (Phase.LIQUIDATION, Phase.CLOSING_AUCTION) and self.pf.positions:
            for sym, p in list(self.pf.positions.items()):
                if not p.exiting and not self.om.active_order(sym):
                    p.exiting = True
                    spawn(self._exit(sym, p.qty, ExitReason.MARKET_CLOSE))
        # 킬 스위치
        if self.risk.check_kill_switch() or (self.risk.kill.active and not self._kill_handled):
            await self._handle_kill()
        if self.risk.kill.active and self.pf.positions and self._is_market_hours():
            for sym, p in list(self.pf.positions.items()):
                if not p.exiting and not self.om.active_order(sym):
                    p.exiting = True
                    spawn(self._exit(sym, p.qty, ExitReason.KILL_SWITCH))
        # WS 장기 단절 알림 + 데이터 품질 기록 (장중 끊긴 시간·횟수)
        conn = self.md.conn
        if self.status_msg.startswith("브로커 연결 실패") and conn.connected:
            self.status_msg = ""                  # 켤 때 막혔다가 풀렸다
        self._dq_track(conn)
        if conn.down_since_mono and self._is_market_hours():
            down = self.clock.monotonic() - conn.down_since_mono if self.mode == "demo" else \
                asyncio.get_event_loop().time() - conn.down_since_mono
            if down > self.s.api.ws_long_outage_alert_s and not self._ws_alerted:
                self._ws_alerted = True
                msg = f"실시간 시세 연결이 {int(down)}초째 끊겨 있습니다 ({conn.last_error})."
                if getattr(self.md, "ip_blocked", False):    # 같은 원인(허용 IP)을 이미 알렸다
                    self.log("warn", msg, "alert")
                else:
                    self._alert("WS_DOWN", msg)
        elif conn.connected:
            self._ws_alerted = False
        # 일일 리포트
        if self.phase == Phase.AFTER and self._report_sent_day != self.day.isoformat():
            self._report_sent_day = self.day.isoformat()
            # 재시작(업데이트)해도 같은 날 리포트를 다시 보내지 않게 기록해 둔다 (화면용 이벤트는 그대로)
            again = self.interactive and self.db.kv_get("report_sent_day") == self.day.isoformat()
            if self.interactive and not again:
                self.db.kv_set("report_sent_day", self.day.isoformat())
            rep = self.db.daily_report(self.day.isoformat(), self.risk.capital)
            rep["market"] = self.market
            self.events.publish("report", rep)
            if not again:
                self.log("info", format_report(rep).replace("\n", " | "), "report")
                if self.s.notify.daily_report:
                    self.notifier.fire("REPORT", format_report(rep), throttle_s=0)
            st = self.__dict__.get("full_stats")
            if st and st["day"] == self.day and not again and st["ok"] + st["miss"]:
                self.log("info", f"분봉 거래량 맞춤: {st['ok']}개 (못 받음 {st['miss']}개) · 실시간 체결은 전체의 "
                                 f"{st['live'] / st['full']:.0%}" if st["full"] else f"분봉 거래량 맞춤: 못 받음 {st['miss']}개", "data")
            if self.journal.enabled and self.pf.trades:
                from storage.day_report import write_day_report
                path = write_day_report(self)
                if path:
                    self.log("info", "오늘 매매 보고서를 만들었습니다 (기록 칸의 '보고서' 버튼)", "report")
        self._guard("페이퍼 전략 맞추기", self._follow_peer)
        self._guard("개장 전 브리핑", lambda: self._maybe_brief(now))
        await self._guard_async("경제 일정 정리", lambda: self._event_flatten(now))
        # 시작 직후·미뤄 둔 자동 판단: 모든 시장이 장외일 때 (10분마다 확인)
        # 12-09: 08:40 에 멈춘 계산을 08:47 에 '장 마감 뒤 이어서'로 다시 켜 09:06(장중)까지 돌았다 → 장 시작 준비 중엔 안 켠다
        if (self.tuner is not None and not self._is_market_hours() and self.phase in (Phase.CLOSED, Phase.AFTER)
                and self.clock.monotonic() > self._tune_check_at):
            self._tune_check_at = self.clock.monotonic() + 600
            today = self.day.isoformat()
            ckey = f"{today}{'' if self.phase == Phase.AFTER else '-pre'}"   # 마감 뒤 한 번, 다음 장 전에도 한 번 (끊겼을 때)
            if (getattr(self.tuner, "lane", "") and not self.others_busy()
                    and (self.collected or {}).get("day") not in (ckey, today)
                    and not (self.collected or {}).get("running")):
                self.collected = {"day": ckey, "n": None, "at": None, "running": True}
                spawn(self._collect_penny(ckey))
            if (not self._tune_wait and getattr(self, "_fill_day", None) != today and self.phase == Phase.AFTER
                    and not (self._tune_task and not self._tune_task.done())):
                try:
                    need = self.tuner.needs_today()
                except Exception:  # noqa: BLE001
                    need = False
                if need:
                    self._fill_day = today             # 오늘 장이 끝났는데 성적표에 오늘이 없음 → 한 번만 채움
                    self._tune_wait = "오늘 성적 채우기"
            if (self._tune_wait or self._active_stale()) and not self.others_busy():
                why, self._tune_wait = self._tune_wait or "시작", ""
                self._maybe_start_tune(why)
            elif self._explore_ready():
                self._start_explore()                  # 할 계산이 없으면 조합 탐색 (10분마다 확인, 하루 몫까지)
        # 장 마감 뒤 자동 판단 (하루 한 번)
        if self.phase == Phase.AFTER and self.tuner is not None and self._tuned_day != self.day.isoformat():
            if self._tuned_after_close():
                self._tuned_day = self.day.isoformat()       # 오늘 장 마감 뒤에 이미 계산함 (재시작해도 다시 안 함)
            else:
                self._maybe_start_tune("장 마감")

    def _events_view(self) -> dict | None:
        from core.econ import upcoming
        ev = getattr(self, "events_today", None)
        up = upcoming(self.clock.now().astimezone(self.tz).date() + timedelta(days=1), 7, self.market)
        return {"today": ev, "upcoming": [{"day": u["day"], "names": u["names"], "big": u["size_factor"] < 1} for u in up]}

    # ------------------------------------------------------------------ 시세 데이터 품질
    def _dq_track(self, conn) -> None:
        dq = self.__dict__.setdefault("_dq", {"day": "", "down_s": 0.0, "outages": 0, "rc0": None, "last": None, "was_down": False})
        day = self.day.isoformat()
        if dq["day"] != day:
            dq.update(day=day, down_s=0.0, outages=0, rc0=getattr(conn, "reconnects", 0), last=None, was_down=False)
        now = self.clock.monotonic()
        down = bool(getattr(conn, "down_since_mono", 0)) and not getattr(conn, "connected", True)
        if self._is_market_hours() and dq["last"] is not None and down:
            dq["down_s"] += min(60.0, now - dq["last"])
        if down and not dq["was_down"] and self._is_market_hours():
            dq["outages"] += 1
        dq["was_down"], dq["last"] = down, now

    def dq_view(self) -> dict:
        dq = getattr(self, "_dq", None) or {}
        conn = self.md.conn
        rc0 = dq.get("rc0")
        return {"ws_down_s": round(dq.get("down_s", 0.0)), "ws_outages": dq.get("outages", 0),
                "reconnects": (getattr(conn, "reconnects", 0) - rc0) if rc0 is not None else 0,
                "clock_skew": self.clock_skew}

    def _maybe_brief(self, now: datetime) -> None:
        """개장 10분 전 텔레그램 브리핑 (시장마다 하루 한 번). 화면에서 쓰는 실거래·페이퍼 엔진만."""
        if self.shadow or not self.interactive or self.mode not in ("paper", "live") or not self.notifier.enabled:
            return
        loc = now.astimezone(self.tz)
        if self.schedule.holiday or loc.weekday() >= 5:
            return
        op = datetime.combine(loc.date(), self.schedule.open_t, tzinfo=self.tz)
        if not (op - timedelta(minutes=BRIEF_MIN) <= loc < op):
            return
        day = loc.date().isoformat()
        if self.db.kv_get("brief_day") == day:
            return
        self.db.kv_set("brief_day", day)
        self.notifier.fire("BRIEF", self.brief_text(), throttle_s=0)

    def brief_text(self) -> str:
        """개장 전 브리핑: 오늘 전략·운용 금액·시장·감시 후보·재료·지난 거래일 (화면 '지금 하는 일'과 같은 내용을 짧게)."""
        loc = self.clock.now().astimezone(self.tz)
        snap = self.snapshot(light=False)
        story = {it["k"]: it["t"] for it in ((snap.get("sit") or {}).get("story") or [])}
        tier = self.risk.tier()
        lines = [f"[{self.prof.label}] 개장 {BRIEF_MIN}분 전 브리핑 {loc.month}/{loc.day} ({'월화수목금토일'[loc.weekday()]})",
                 f"운용 {fmt_money(self.market, self.risk.capital)} · 최대 {tier['max_positions']}종목 · 자동 매매 "
                 + ("실거래 잠금 (실제로는 사지 않습니다)" if self.risk.locked() else
                    "켜짐" if not self.risk.manual_pause else "꺼짐 (▶ 시작을 눌러야 삽니다)")]
        if self.risk.slow_reason:
            lines.append(f"감속: {self.risk.slow_reason}")
        for k in ("전략", "시장", "감시", "재료", "주의", "다음"):
            if story.get(k):
                lines.append(f"{k}: {story[k]}")
        last = self.db.daily_summary(1)
        if last:
            d = last[0]
            lines.append(f"지난 거래일 {d['day'][5:].replace('-', '/')}: {fmt_money(self.market, d['net'], True)} "
                         f"({d['trades']}회, 승 {d['wins']})")
        ev = getattr(self, "events_today", None)
        if ev and ev.get("names"):
            rule = []
            if ev["size_factor"] < 1 and ev.get("mode") != "off":
                rule.append(ev.get("mode_label") or "매수 수량 절반")
            if ev.get("no_entry_after") and ev.get("mode") != "off":
                rule.append(f"{ev['no_entry_after'].strftime('%H:%M')} ET 부터 신규 매수 없음 · {ev['flatten_at'].strftime('%H:%M')} 보유 정리")
            lines.append(f"경제 일정: {' · '.join(ev['names'])}" + (f" → {', '.join(rule)}" if rule else ""))
        if ev and ev.get("stale"):
            lines.append("경제 일정표가 끝났습니다. 업데이트가 필요합니다")
        if getattr(self, "autoblock_view", None):
            lines.append("자동 제외: " + ", ".join(b["name"] for b in self.autoblock_view))
        if self.market == "US" and self.fx_krw:
            lines.append(f"환율 {self.fx_krw:,.1f}원")
        return "\n".join(lines)

    def _new_day(self, now: datetime) -> None:
        self._persist_state()
        self.day = now.date()
        self.om.protect_until = None
        if self.shadow and self.paper is not None and not self.pf.positions and not self.om.active_orders():
            self.paper.cash = float(self.s.risk.capital)     # 실거래 옆 페이퍼는 매일 같은 가상 금액에서 시작 (날마다 비교되게)
        self.pf.realized_today = 0.0
        self.pf.trades.clear()
        self.risk.entries_today.clear()
        self.risk.kill = type(self.risk.kill)()
        self.risk.safe_mode = ""
        self._kill_handled = self._liq_started = self._deadline_forced = False
        self.log("info", f"새 거래일 {self.day.isoformat()}")
        self._guard("경제 일정", self._apply_events)
        self._guard("자주 진 종목", self._refresh_autoblock)
        self._slip = {}
        if self._profile_dirty and not self.pf.positions:
            self.reload_profile()
        self._today_pick = self.s.wf_pick or self._default_pick()

    async def _start_liquidation(self) -> None:
        self._liq_started = True
        await self.om.cancel_all(Purpose.ENTRY, "장 마감 청산")
        if self.pf.positions:
            self.log("warn", f"장 마감 청산 시작 — {len(self.pf.positions)}종목", "schedule")
        for sym, p in list(self.pf.positions.items()):
            p.exiting = True
            spawn(self._exit(sym, p.qty, ExitReason.MARKET_CLOSE))
        spawn(self._confirm_flat("장 마감 전량 청산 완료"))

    async def _confirm_flat(self, msg: str) -> None:
        for _ in range(240):
            await asyncio.sleep(0.5)
            if not self.pf.positions and not self.om.active_orders():
                self._alert("FLAT", msg)
                return

    async def _handle_kill(self) -> None:
        self._kill_handled = True
        k = self.risk.kill
        self.events.publish("kill", k.__dict__)
        self._alert("KILL_SWITCH", f"킬 스위치 발동: {k.reason}. 신규 주문 차단, 미체결 취소, 전량 청산합니다.")
        await self.om.cancel_all(Purpose.ENTRY, "킬 스위치")
        for sym, p in list(self.pf.positions.items()):
            p.exiting = True
            spawn(self._exit(sym, p.qty, ExitReason.KILL_SWITCH))
        self._persist_state()

    async def _scanner_loop(self) -> None:
        await asyncio.sleep(0.5)
        while True:
            if self.phase in (Phase.PREOPEN, Phase.OPENING, Phase.TRADING, Phase.NO_NEW_ENTRY) \
                    and not self.risk.kill.active:
                try:
                    await self.scanner.scan()
                except Exception as e:
                    log.exception("scan: %r", e)
                self._save_watch()
            elif self.pf.positions:
                self.scanner.held = set(self.pf.positions)
                await self._set_subs(self.scanner.subscriptions())
            await asyncio.sleep(self._real(self.s.scanner.interval_s))

    def _cache_index_bars(self, force: bool = False) -> None:
        """국내 지수 1분봉을 10분마다 분봉 캐시에 쌓는다. 토스는 지수 분봉을 최근분만 주므로,
        이렇게 모아 두면 자동 판단 리플레이가 ETF 대용 대신 실제 지수 흐름을 쓴다."""
        if self.market != "KR" or not self.interactive or self.regime.proxy or self.shadow:
            return
        now = time.monotonic()
        if not force and now - getattr(self, "_idx_cached_at", 0.0) < 600:
            return
        self._idx_cached_at = now
        rows = {ix: st.bars1 for ix, st in self.regime.indices.items() if st.bars1}
        if not rows:
            return
        try:
            from storage.logger_db import LoggerDB
            db = LoggerDB(self.s.db_path.replace(".sqlite3", "_cache.sqlite3"), "cache")
            try:
                for ix, bars in rows.items():
                    db.cache_candles(f"IDX:{ix}", "1m", [(b["t"].isoformat(), b["o"], b["h"], b["l"], b["c"], b.get("v", 0.0))
                                                         for b in bars])
            finally:
                db.close()
        except Exception as e:  # noqa: BLE001
            log.debug("지수 분봉 캐시 실패: %r", e)

    def _update_vol(self) -> None:
        """변동성 큰 동안 수량 절반 (risk.vol_scale 후보): 지수 1분 변동성(최근 30분)이 기준을 넘으면 0.5."""
        if not getattr(self.s.risk, "vol_scale", False):
            self.risk.vol_factor, self.risk.vol_reason = 1.0, ""
            return
        v = self.regime.intraday_vol()
        hi = v is not None and v > self.s.risk.vol_cap
        f = 0.5 if hi else 1.0
        if f != getattr(self.risk, "vol_factor", 1.0) and self.interactive:
            vt = f"{v * 100:.3f}%" if v is not None else "자료 없음"
            self.log("info", f"지수 1분 변동성 {vt} {'> 기준 → 매수 수량 절반' if hi else '→ 평소 수량'}", "risk")
        self.risk.vol_factor = f
        self.risk.vol_reason = f"지수 1분 변동성 {v * 100:.3f}% (기준 {self.s.risk.vol_cap * 100:.2f}%)" if hi else ""

    async def _regime_step(self) -> None:
        """시장 필터 갱신 + 잠금 변화 처리(인버스 정리) + 인버스 보유 진입. 실거래·백테스트 공용."""
        was = self.regime.lock_reason
        await self.regime.update()
        self._guard("변동성 수량 조절", self._update_vol)
        if self.regime.lock_reason != was:
            # 잠금 이유의 숫자(등락률·봉 수)는 매분 바뀌므로, 잠김·해제나 이유의 종류가 바뀔 때만 기록 (로그 도배 방지)
            if _reason_kind(self.regime.lock_reason) != _reason_kind(was):
                self.log("warn" if self.regime.lock_reason else "info",
                         f"시장 필터: {self.regime.lock_reason or '해제'}", "regime")
            inv = self._inverse()
            if inv and self.regime.lock_reason and not was:
                mono = self.clock.monotonic()          # 지수가 -1.5% 근처를 오가면 잠김·해제가 1분마다 바뀐다 → 30분에 한 번만
                if mono - getattr(self, "_inv_watch_log", -1e9) >= 1800:
                    self._inv_watch_log = mono
                    self.log("info", f"하락장 대응: 인버스 ETF 감시 시작 ({', '.join(sorted(inv))})", "regime")
            if inv and was and not self.regime.lock_reason and (self.s.regime.inverse_exit_on_unlock
                                                                 or self.s.regime.inverse_mode == "hold"):
                for sym in [s for s in inv if s in self.pf.positions]:
                    p = self.pf.positions[sym]
                    if not p.exiting:
                        p.exiting = True
                        await self._exit(sym, p.qty, ExitReason.REGIME_EXIT, "시장 회복: 인버스 정리")
        self._cache_index_bars()
        try:
            await self._inverse_hold_tick()
        except Exception as e:
            log.exception("inverse hold: %r", e)
        try:
            await self._bull_hold_tick()
        except Exception as e:  # noqa: BLE001
            log.exception("bull hold: %r", e)

    def _update_governor(self) -> None:
        """실전 성적 감속: 이 모드로 실제 체결된 최근 거래일 손익이 나쁘면 수량을 줄인다 (백테스트와 실전이 어긋날 때의 안전판)."""
        n = self.s.risk.perf_slow_days
        rows = self.db.daily_summary(n, strategy_only=True)
        pr, pd = self._paper_perf() if self.mode == "live" else (None, 0)
        if self.risk.update_performance(sum(r["net"] for r in rows), len(rows), pr, pd):
            self.log("warn" if self.risk.slow_reason else "info",
                     self.risk.slow_reason or "실전 성적 회복: 매수 수량을 평소대로 되돌렸습니다", "risk")

    def _paper_perf(self) -> tuple[float | None, int]:
        """같은 시장 페이퍼(실거래 옆)의 최근 거래일 손익을 가상 운용 금액 대비 비율로 (실거래 감속 판단용)."""
        from execution.risk_manager import PAPER_SLOW_DAYS
        rows = self.db._query("""SELECT day, SUM(net) AS net FROM trades WHERE mode='paper'
                                 GROUP BY day ORDER BY day DESC LIMIT ?""", (PAPER_SLOW_DAYS,))
        if not rows:
            return None, 0
        try:
            v = self.db._query("SELECT value FROM kv WHERE key='paper:shadow_capital'")
            cap = float(json.loads(v[0]["value"])) if v else 0.0
        except (TypeError, ValueError, IndexError):
            cap = 0.0
        cap = cap or PAPER_CAPITAL.get(self.market, 0.0)
        if cap <= 0:
            return None, 0
        return sum(float(r["net"] or 0) for r in rows) / cap, len(rows)

    def trade_view(self, day: str, symbol: str, entry_time: str) -> dict:
        """지난 거래 다시 보기: 그날 1분봉과 매수·매도 위치, 신호·주문 기록."""
        from execution.insights import read_trade
        rows = self.db._query("""SELECT day, symbol, name, entry_time, exit_time, qty, entry_price, exit_price, gross, costs, net, reason
                                 FROM trades WHERE mode=? AND day=? AND symbol=? AND entry_time=? LIMIT 1""",
                              (self.mode, day, symbol, entry_time))
        if not rows:
            return {"ok": False, "msg": "거래 기록을 찾지 못했습니다"}
        t = rows[0]
        cached = None
        try:
            st, en = t["entry_time"][:10] + "T00:00:00", t["exit_time"][:10] + "T23:59:59"
            cached = self.db.cached_candles(symbol, "1m", st, en)
        except Exception:  # noqa: BLE001
            cached = None
        return {"ok": True, "market": self.market, "currency": self.prof.currency,
                **read_trade(self._journal_dir(), self.market, self.mode, t, cached)}

    async def _regime_loop(self) -> None:
        gov_at = 0.0
        while True:
            if self.interactive and self.clock.monotonic() >= gov_at:
                gov_at = self.clock.monotonic() + 60
                self._guard("성적 감속 계산", self._update_governor)
                if self.clock.monotonic() >= getattr(self, "_ab_at", 0.0):
                    self._ab_at = self.clock.monotonic() + 1800
                    self._guard("자주 진 종목", self._refresh_autoblock)
            if self.phase not in (Phase.CLOSED, Phase.AFTER):
                await self._regime_step()
            if self.saver is not None:
                await self._guard_async("장기 모으기 입금 확인", self._saver_cash_check)
                await self._guard_async("장기 모으기", self._saver_tick)
            if self.intel is not None and self.intel.on and self.phase != Phase.CLOSED \
                    and (self._intel_task is None or self._intel_task.done()):
                self._intel_task = asyncio.ensure_future(self._guard_async("재료 확인", self.intel.tick))
            if self.interactive and not self.shadow and (self._snap_task is None or self._snap_task.done()):
                # 따로 돌린다: 감시 종목 20개 조회가 몇 초 걸려도 시장 필터·청산 감시가 기다리지 않게
                self._snap_task = asyncio.ensure_future(self._guard_async("수급·호가 기록", self._flow_refresh))
            # 지수 카드: 장 밖(개장 전·마감 후·휴장)에도 마지막 거래일 지수와 등락을 보여준다
            if self.interactive and self.regime.need_display:
                await self._guard_async("지수 표시", self.regime.refresh_display)
            await asyncio.sleep(self._real(10))

    # ------------------------------------------------------------------ 뒤에서 도는 작업의 실패 감시
    def _fail(self, name: str, e: Exception | None) -> None:
        """뒤에서 도는 작업이 3번 연속 실패하면 한 번 경고를 남기고, 다시 되면 회복을 알린다 (조용히 멈춰 있지 않게)."""
        fails = self.__dict__.setdefault("_fails", {})
        if e is None:
            if fails.get(name, 0) >= 3:
                self.log("info", f"{name} 다시 정상")
            fails[name] = 0
            return
        n = fails.get(name, 0) + 1
        fails[name] = n
        log.debug("%s 실패: %r", name, e)
        if n == 3:
            self.log("warn", f"{name}이(가) 계속 실패합니다: {e!r}"[:200])

    def _guard(self, name: str, fn) -> None:
        try:
            fn()
        except Exception as e:  # noqa: BLE001
            self._fail(name, e)
        else:
            self._fail(name, None)

    async def _guard_async(self, name: str, fn) -> None:
        try:
            await fn()
        except Exception as e:  # noqa: BLE001
            self._fail(name, e)
        else:
            self._fail(name, None)


    async def _order_loop(self) -> None:
        while True:
            try:
                await self.om.manage()
            except Exception as e:
                log.exception("orders: %r", e)
            await asyncio.sleep(0.25 if self.mode == "demo" else 0.5)

    async def _reconcile_loop(self) -> None:
        while True:
            await asyncio.sleep(self._real(self.s.execution.reconcile_interval_s))
            if self.phase in (Phase.CLOSED,) and not self.pf.positions:
                continue
            try:
                await self.rec.run()
                self.scanner.held = set(self.pf.positions)
            except Exception as e:
                log.exception("reconcile: %r", e)

    async def _persist_loop(self) -> None:
        while True:
            await asyncio.sleep(5)
            self._persist_state()
            if self.lane_live:
                self._claim_sync()

    async def _ui_loop(self) -> None:
        while True:
            await asyncio.sleep(0.25)
            if self._ui_prices:
                batch, self._ui_prices = self._ui_prices, {}
                self.events.publish("ticks", batch)
            self.events.publish("state", self.snapshot(light=True))

    def _real(self, sim_seconds: float) -> float:
        return sim_seconds / self.clock.speed if self.mode == "demo" else sim_seconds

    # ------------------------------------------------------------------ UI 명령
    # ------------------------------------------------------------------ 주문 테스트 (설정 → 사용자가 직접 실행)
    TEST_SYMBOL = {"KR": "114800", "US": "F"}      # KODEX 인버스 / Ford: 싸고 거래 많고 호가 촘촘함

    async def _await_order(self, broker_id: str, timeout: float = 30.0):
        u = None
        t0 = self.clock.monotonic()
        while self.clock.monotonic() - t0 < timeout:
            try:
                u = await self.trading.get_order(broker_id)
            except BrokerError:
                u = None
            st = BROKER_STATUS_MAP.get(u.status) if u else None
            if st is not None and st.terminal:
                return u, st
            await asyncio.sleep(0.7)
        return u, None

    async def test_order(self, symbol: str | None = None) -> dict:
        """실거래 경로 점검: 1주 시장가 매수 → 체결되면 바로 1주 시장가 매도. 봇 장부·손익에는 넣지 않는다."""
        if self.mode != "live" or not isinstance(self.trading, TossClient):
            return {"ok": False, "msg": "실거래 모드에서만 할 수 있습니다 (페이퍼는 가상 체결이라 실제 주문 경로를 거치지 않음)"}
        if self.live_locked():
            return {"ok": False, "msg": LOCK_MSG}
        if self.phase not in (Phase.OPENING, Phase.TRADING, Phase.NO_NEW_ENTRY, Phase.LIQUIDATION):
            return {"ok": False, "msg": f"정규장 시간에만 할 수 있습니다 (지금: {self.phase.label})"}
        if getattr(self, "_test_busy", False):
            return {"ok": False, "msg": "이미 테스트 중입니다"}
        sym = (str(symbol).strip().upper() if symbol else "") or self.TEST_SYMBOL[self.market]
        if sym in self.pf.positions or self.om.active_order(sym) is not None:
            return {"ok": False, "msg": f"봇이 {self.scanner.name(sym)} 을(를) 거래 중이라 다른 종목으로 하세요"}
        self._test_busy = True
        self.rec.ignore = set(self.rec.ignore) | {sym}
        steps, t0 = [], self.clock.monotonic()

        def step(msg):
            steps.append(msg)
            self.log("info", f"주문 테스트: {msg}", "test")
        try:
            try:
                info = await self.md.get_stocks([sym])
                name = info[sym].name if sym in info else sym
            except BrokerError as e:
                return {"ok": False, "msg": f"종목을 찾을 수 없습니다 ({sym}): {e.code}", "steps": steps}
            try:
                bp = await self.trading.get_buying_power(market=self.market)
            except BrokerError as e:
                return {"ok": False, "msg": f"주문가능금액 조회 실패: {e.code} {e.message}", "steps": steps}
            book = None
            try:
                book = await self.md.get_orderbook(sym)
            except BrokerError:
                pass
            ask = (book or {}).get("ask") or self.last_price(sym)
            step(f"{name} · 주문가능 {fmt_money(self.market, bp)} · 매도호가 {fmt_px(sym, ask) if ask else '-'}")
            if ask and bp < ask * 1.01:
                return {"ok": False, "msg": f"주문가능금액이 1주 가격보다 적습니다 ({fmt_money(self.market, bp)})", "steps": steps}
            try:
                bid_id = await self.trading.place_order(new_client_id("tst"), sym, Side.BUY, 1, OrderType.MARKET, None)
                self.note_oid(bid_id, "bot")
            except BrokerError as e:
                return {"ok": False, "msg": f"매수 주문 거부: {e.code} {e.message}", "steps": steps, "stage": "buy"}
            step("매수 주문 접수")
            bu, bst = await self._await_order(bid_id)
            if bst != OrderState.FILLED:
                if bst is None:
                    try:
                        await self.trading.cancel_order(bid_id)
                    except BrokerError:
                        pass
                return {"ok": False, "stage": "buy", "steps": steps,
                        "msg": f"매수가 체결되지 않았습니다 ({bu.status if bu else '응답 없음'}). 주문은 취소했습니다"}
            bpx = bu.avg_fill_price or 0.0
            step(f"매수 체결 {fmt_px(sym, bpx)}")
            try:
                sid = await self.trading.place_order(new_client_id("tst"), sym, Side.SELL, 1, OrderType.MARKET, None)
                self.note_oid(sid, "bot")
            except BrokerError as e:
                self.pf.baseline[sym] = self.pf.baseline.get(sym, 0) + 1     # 남은 1주는 사용자 보유분으로 (봇이 건드리지 않음)
                return {"ok": False, "stage": "sell", "steps": steps,
                        "msg": f"매도 주문 거부: {e.code} {e.message}. 산 1주는 토스 앱에서 직접 팔아 주세요"}
            step("매도 주문 접수")
            su, sst = await self._await_order(sid)
            if sst != OrderState.FILLED:
                self.pf.baseline[sym] = self.pf.baseline.get(sym, 0) + 1
                return {"ok": False, "stage": "sell", "steps": steps,
                        "msg": f"매도가 아직 체결되지 않았습니다 ({su.status if su else '응답 없음'}). 토스 앱에서 확인해 주세요"}
            spx = su.avg_fill_price or 0.0
            fees = (bu.commission + bu.tax + su.commission + su.tax)
            net = spx - bpx - fees
            secs = self.clock.monotonic() - t0
            step(f"매도 체결 {fmt_px(sym, spx)}")
            msg = (f"정상: {name} 1주 매수 {fmt_px(sym, bpx)} → 매도 {fmt_px(sym, spx)}, "
                   f"수수료·세금 {fmt_money(self.market, fees)}, 손익 {fmt_money(self.market, net, signed=True)}, {secs:.1f}초")
            self.log("info", f"주문 테스트 {msg}", "test")
            self.notifier.fire("TEST", f"[{self.prof.label}] 주문 테스트 {msg}", 0)
            self.journal.write(self.clock.now(), "test_order", s=sym, buy=bpx, sell=spx, fees=fees, secs=round(secs, 1))
            return {"ok": True, "msg": msg, "steps": steps, "buy": bpx, "sell": spx, "fees": fees, "net": net,
                    "secs": round(secs, 1), "symbol": sym, "name": name}
        except Exception as e:
            log.exception("test_order: %r", e)
            return {"ok": False, "msg": f"테스트 중 오류: {e!r}", "steps": steps}
        finally:
            self._test_busy = False
            # 매도 체결이 잔고 조회에 반영될 시간을 준 뒤 대조 제외를 푼다
            asyncio.get_running_loop().call_later(20, lambda: self.rec.ignore.discard(sym))   # noqa: B023

    # ------------------------------------------------------------------ 대기 자금 모으기 (기본 꺼짐)
    SAVER_DEMO_PX = {"069500": 58_000.0, "360750": 24_500.0, "411060": 31_000.0}

    async def _saver_price(self, sym: str) -> float | None:
        fn = getattr(self.md, "get_orderbook", None)
        if fn is not None:
            try:
                book = await fn(sym)
                if book and book.get("ask"):
                    return float(book["ask"])
            except BrokerError:
                pass
        return self.last_price(sym) or (self.SAVER_DEMO_PX.get(sym) if self.mode == "demo" else None)

    # ------------------------------------------------------------------ 장기 모으기 입금 안내 (12-23 사용자 요청)
    # 사기 전에 (장이 열리기 전이라도) 오늘 살 몫에 계좌 돈이 모자라면 얼마를 넣어야 하는지 텔레그램·앱으로 알린다.
    CASH_CHECK_FROM = dtime(7, 30)

    def _saver_start(self):
        """오늘 장기 모으기가 사기 시작하는 시각 (평소 10시, 개장이 늦춰진 날은 개장 1시간 뒤)."""
        from execution.saver import start_time
        return start_time(getattr(getattr(self, "schedule", None), "open_t", None))

    def _saver_reserve(self) -> float:
        """장기 모으기가 남겨 둘 단타 운용 몫. 실거래 잠금이면 단타가 실제로 사지 않으니 남길 필요가 없다."""
        if self.s.risk.capital_max or self.live_locked():
            return 0.0
        return max(0.0, self.risk.capital - sum(p.qty * p.avg_price for p in self.pf.positions.values()))

    async def _saver_ask(self, sym: str) -> float | None:
        px = await self._saver_price(sym)
        if px:
            return px
        try:                                          # 장 밖이라 호가·체결가가 없으면 전 거래일 종가
            rows = await self.md.get_daily_candles(sym, 2)
            return float(rows[-1]["c"]) if rows else None
        except Exception:  # noqa: BLE001
            return None

    def _saver_cash_alert(self, day: str, need: float, bp: float, reserve: float, what: str, when: str = "오늘 10시에") -> None:
        short = need - (bp - reserve)
        sv = self.saver
        if short <= 0:
            if (sv.st.get("cash") or {}).get("day") == day:
                sv.st["cash"] = None
                sv.save()
            return
        dep = math.ceil(short / 1000) * 1000                  # 천 원 단위로 올림
        msg = (f"장기 모으기: {when} {what} 사려면 증권 계좌에 {fmt_money(self.market, dep)} 입금해 주세요 "
               f"(필요 {fmt_money(self.market, need)} · 주문가능 {fmt_money(self.market, bp)}"
               + (f" · 단타 운용 몫 {fmt_money(self.market, reserve)} 남김" if reserve > 0 else "") + ")"
               + (" 입금되면 오늘 장중에 자동으로 삽니다." if when == "지금" else ""))
        old = sv.st.get("cash") or {}
        same_day = old.get("day") == day
        told = float(old.get("told") or 0.0) if same_day else 0.0          # 오늘 이미 알린 금액
        moved = same_day and abs(float(old.get("bp") or 0.0) - bp) >= 1000  # 계좌 돈이 바뀜 (일부만 입금 등)
        # 같은 날에는 한 번만 알린다. 다시 알리는 것은 필요한 돈이 눈에 띄게 늘었거나(2,000원·5% 이상) 계좌 돈이 바뀌어 금액이 달라졌을 때뿐.
        # 12-25: 5분마다 다시 보게 되면서, 호가가 조금 움직여 올림 경계(19,000 ↔ 20,000원)를 넘나들 때마다 알림이 갈 수 있었다
        fire = (not same_day) or told <= 0 or dep >= told + max(2000.0, told * 0.05) or (moved and dep != told)
        sv.st["cash"] = {"day": day, "deposit": dep, "need": need, "bp": bp, "msg": msg, "told": dep if fire else told}
        sv.save()
        if fire:
            self.log("warn", msg, "save")
            self.notifier.fire("SAVE_CASH", msg, 0)

    @staticmethod
    def _weekdays_left(now, include_today: bool) -> int:
        """이번 달 남은 거래일 수 (주말·알려진 휴장일 제외. 임시공휴일은 모름 → '약')."""
        from core import krx_days
        return krx_days.left_in_month(now.date(), include_today)

    def _saver_pending(self, now) -> bool:
        """오늘 장기 모으기 차례가 아직 남았나: 거래일이고, 오늘 차례를 끝내지 않았고, 장이 끝나기 전."""
        from core import krx_days
        d = now.date()
        if not krx_days.is_trading_day(d):
            return False
        if self.schedule.holiday and self.__dict__.get("_cal_day", d.isoformat()) == d.isoformat():
            return False                                   # 토스 캘린더가 오늘 휴장이라고 함 (임시공휴일 등)
        close = getattr(self.schedule, "close_t", None) or dtime(15, 30)
        return self.saver.st.get("done_day") != d.isoformat() and now.time() < close

    def _saver_month(self, now, bp: float, asks: dict | None = None) -> dict:
        """이번 달에 실제로 사게 될 것과 그 돈, 그리고 다음 매수 (12-25: 지금 가격·하루 금액 그대로 미리 돌려 본다).
        12-23 판은 '모은 돈 + 남은 평일 × 하루 금액'을 필요한 돈으로 봤다. 하루 금액이 작으면 이번 달에 살 차례가 없는데도
        입금하라고 했다 (12-24: 하루 1,000원 · 남은 4일 · '5,000원 입금' 안내. 실제 다음 매수는 약 50거래일 뒤)."""
        from core import krx_days
        from execution.saver import plan_text
        sv = self.saver
        d = now.date()
        day = d.isoformat()
        pending = self._saver_pending(now)
        days = krx_days.left_in_month(d, pending)
        avail = max(0.0, bp - self._saver_reserve())
        out = {"month": now.strftime("%Y-%m"), "days": days, "available": round(avail), "at": now.isoformat(timespec="minutes"),
               "amount": int(sv.st.get("amount") or 0), "need": 0, "deposit": 0.0, "buys": [], "next": None}
        names = {i["symbol"]: i["name"] for i in sv.st["basket"]}
        dates = krx_days.trading_days(d, 262, include_start=pending)            # 차례 → 날짜 (어림)

        def row(x: dict) -> dict:
            when = dates[x["turn"]] if x["turn"] < len(dates) else None
            return {"in": x["turn"] + (0 if pending else 1), "date": when.isoformat() if when else "",
                    "what": " · ".join(f"{names.get(k, k)} {q}주" for k, q in x["buys"].items()),
                    "cost": round(x["cost"] * 1.01)}                              # 살 때와 같은 여유(1%)
        asks = asks or {}
        sim = sv.simulate(asks, days, pending, day) if days > 0 else []
        out["buys"] = [row(x) for x in sim]
        need = float(sum(r["cost"] for r in out["buys"]))
        out["need"] = round(need)
        out["deposit"] = float(math.ceil((need - avail) / 1000) * 1000) if need > avail else 0.0
        nx = sim[0] if sim else sv.forecast(asks, pending, day)
        out["next"] = row(nx) if nx else None
        out["text"] = plan_text(out, lambda x: fmt_money(self.market, x))
        return out

    async def _saver_month_check(self, now) -> None:
        """30분마다 이번 달 계획을 다시 계산 (장기 투자 탭·텔레그램 메뉴). 그 달 첫 거래일 아침에 한 번 텔레그램."""
        from core import krx_days
        sv = self.saver
        if self.clock.monotonic() < self.__dict__.get("_sv_month_at", 0.0):
            return
        self.__dict__["_sv_month_at"] = self.clock.monotonic() + 1800
        asks = {}
        try:
            bp = await self.trading.get_buying_power(market=self.market)
            for it in list(sv.active()):
                px = await self._saver_ask(it["symbol"])
                if px:
                    asks[it["symbol"]] = px
        except BrokerError:
            asks = {}
        if not asks or len(asks) < len(sv.active()):       # 가격을 다 못 읽으면 어림이 틀어진다 → 5분 뒤 다시 (전 계획은 그대로 둠)
            self.__dict__["_sv_month_at"] = self.clock.monotonic() + 300
            return
        mp = self._saver_month(now, bp, asks)
        sv.st["month"] = mp
        sv.save()
        if now.date() == krx_days.first_in_month(now.date()) and now.time() >= self.CASH_CHECK_FROM \
                and sv.st.get("month_told") != mp["month"]:
            sv.st["month_told"] = mp["month"]
            sv.save()
            msg = f"장기 모으기 {now.month}월 계획: {mp['text']}"
            self.log("info", msg, "save")
            self.notifier.fire("SAVE_CASH", msg, 0)

    async def _calendar_today(self, day: str) -> bool:
        """오늘 장이 열리는 날인가 (토스 장 운영 캘린더). 캘린더는 08:40 '장 시작 준비' 때 받는데 입금 안내는 07:30 부터라,
        휴장일 아침에는 어제 값(휴장 아님)으로 입금하라고 할 수 있었다 → 그날 처음 볼 때 한 번 받는다. 못 받으면 False (2분 뒤 다시)."""
        if self.__dict__.get("_cal_day") != day:
            get = getattr(self.md, "get_market_calendar", None)
            if get is None:
                return not self.schedule.holiday
            if self.clock.monotonic() < self.__dict__.get("_cal_retry", 0.0):
                return False
            try:
                self.schedule.apply_calendar(await get(market=self.market))
            except BrokerError:
                self.__dict__["_cal_retry"] = self.clock.monotonic() + 120
                return False
            self.__dict__["_cal_day"] = day
            if self.schedule.holiday:
                self.log("info", "오늘은 휴장일입니다 (장기 모으기 입금 안내 쉼)", "save")
        return not self.schedule.holiday

    async def _saver_cash_check(self) -> None:
        sv = self.saver
        if sv is None or not sv.st.get("on") or self.mode != "live" or self.shadow or not isinstance(self.trading, TossClient):
            return
        now = self.clock.now()
        day = now.date().isoformat()
        await self._saver_month_check(now)
        if now.weekday() >= 5 or now.time() < self.CASH_CHECK_FROM or now.time() >= self._saver_start():
            return
        if sv.st.get("done_day") == day or sv.busy:
            return
        if not await self._calendar_today(day):
            return
        if (sv.st.get("cash") or {}).get("day") not in (None, day):          # 지난 날 안내는 지운다
            sv.st["cash"] = None
            sv.save()
        if self.clock.monotonic() < self.__dict__.get("_sv_cash_at", 0.0):
            return
        self.__dict__["_sv_cash_at"] = self.clock.monotonic() + 900       # 10시 전까지 15분마다 (입금하면 안내가 사라짐)
        asks = {}
        for it in list(sv.active()):
            px = await self._saver_ask(it["symbol"])
            if px:
                asks[it["symbol"]] = px
        want = sv.preview(day, asks)
        need = sum(q * asks[s] * 1.01 for s, q in want.items() if q > 0)
        if need <= 0:
            if (sv.st.get("cash") or {}).get("day") == day:
                sv.st["cash"] = None
                sv.save()
            return
        try:
            bp = await self.trading.get_buying_power(market=self.market)
        except BrokerError:
            return
        what = " · ".join(f"{(sv.item(s) or {}).get('name', s)} {q}주" for s, q in want.items() if q > 0)
        st = self._saver_start()
        when = f"오늘 {st.hour}시에" if st.minute == 0 else f"오늘 {st.hour}시 {st.minute}분에"
        self._saver_cash_alert(day, need, bp, self._saver_reserve(), what, when)

    async def _saver_tick(self) -> None:
        sv = self.saver
        if sv is None or self.phase not in (Phase.TRADING, Phase.NO_NEW_ENTRY):
            return
        now = self.clock.now()
        day = now.date().isoformat()
        held_items = [i for i in sv.st["basket"] if i["shares"] > 0]
        if held_items and self.clock.monotonic() >= self._saver_px_at:       # 평가액 갱신 (5분마다)
            self._saver_px_at = self.clock.monotonic() + 300
            for it in held_items:
                px = await self._saver_price(it["symbol"])
                if px:
                    it["px"] = px
        if not sv.due(day, now.time(), self._saver_start()) or self.clock.monotonic() < self.__dict__.get("_sv_retry_at", 0.0):
            return
        # 12-23 사용자 '다시 사게 해': 실거래 잠금이 켜져 있어도 장기 모으기는 산다. 잠금 때문에 단타가 정지 상태인 건
        # 이유가 아니므로 그때는 정지·실거래 시작 여부를 보지 않는다 (킬스위치는 그대로 따름)
        if self.risk.kill.active:
            sv.skip(day, "킬스위치가 켜져 있어 기다리는 중", done=False)
            return
        if not self.live_locked() and (self.risk.manual_pause or (self.mode == "live" and not self.risk.armed)):
            sv.skip(day, "자동 매매가 꺼져 있어 기다리는 중", done=False)
            return
        busy = [i["name"] for i in sv.active() if i["symbol"] in self.pf.positions or self.om.active_order(i["symbol"]) is not None]
        if busy:
            sv.skip(day, f"봇이 {busy[0]} 을(를) 단타로 거래 중이라 기다리는 중", done=False)
            return
        sv.busy = True
        notes: list[str] = []
        short = False                            # 계좌 돈이 모자라 못 산 몫이 있나
        try:
            sv.fund(day)
            bp = None
            if self.mode == "live" and isinstance(self.trading, TossClient):
                try:
                    bp = await self.trading.get_buying_power(market=self.market)
                except BrokerError as e:
                    sv.skip(day, f"주문가능금액 조회 실패 ({e.code}), 잠시 뒤 다시 시도", done=False)
                    return
            asks = {}
            for it in list(sv.active()):
                asks[it["symbol"]] = await self._saver_price(it["symbol"])
            want = sv.pooled_plan({k: v for k, v in asks.items() if v})
            pool = sum(float(i["carry"]) for i in sv.active())
            for it in list(sv.active()):
                sym = it["symbol"]
                ask = asks.get(sym)
                if not ask:
                    notes.append(f"{it['name']} 가격 없음")
                    continue
                qty = want.get(sym, 0)
                if qty <= 0:
                    notes.append(f"{it['name']} 모으는 중 (1주 {fmt_px(sym, ask)})")
                    continue
                if bp is None:                                            # 페이퍼·데모: 가상 체결
                    sv.filled(day, sym, qty, ask, qty * ask * 0.00015)
                    notes.append(f"{it['name']} {qty}주")
                    self.log("info", f"모으기(가상): {it['name']} {qty}주 · {fmt_px(sym, ask)}", "save")
                    self.journal.write(now, "save_buy", s=sym, qty=qty, px=ask, paper=True)
                    continue
                # 단타 운용 금액 몫(아직 사지 않은 부분)은 남겨 두고 그 위의 돈으로만 산다. 못 산 몫은 다음에 이월
                reserve = self._saver_reserve()
                full = qty
                qty = min(qty, int(max(0.0, bp - reserve) // (ask * 1.01)))
                if qty < full:                                            # 돈이 모자라면 입금 안내 (같은 날 같은 금액은 한 번)
                    short = True
                    self._saver_cash_alert(day, full * ask * 1.01, bp, reserve, f"{it['name']} {full}주", when="지금")
                if qty <= 0:
                    notes.append(f"{it['name']} 단타 운용 금액을 남겨 두려고 기다림 (주문가능 {fmt_money(self.market, bp)})" if reserve > 0
                                 else f"{it['name']} 계좌 돈이 모자라 기다림 (주문가능 {fmt_money(self.market, bp)}, 입금되면 오늘 안에 삼)")
                    continue
                got, px, fees, why = await self._saver_buy(sym, qty, ask)
                if got > 0:
                    bp -= got * px + fees
                    sv.filled(day, sym, got, px, fees)
                    notes.append(f"{it['name']} {got}주")
                    self.log("info", f"모으기: {it['name']} {got}주 매수 · {fmt_px(sym, px)}", "save")
                    self.notifier.fire("SAVE", f"모으기: {it['name']} {got}주 매수 {fmt_px(sym, px)}", 0)
                    self.journal.write(now, "save_buy", s=sym, qty=got, px=px)
                elif why:
                    notes.append(f"{it['name']} {why}")
            note = f"{day} " + (" · ".join(notes) if notes else "살 것 없음") + f" · 모은 돈 {round(pool):,}원"
            if short:
                # 12-25: 돈이 모자라 못 사면 그날 차례를 끝내 버려, 안내를 보고 입금해도 다음 거래일까지 사지 않았다
                # → 차례를 끝내지 않고 5분마다 다시 본다 (오늘 몫은 한 번만 넣음, 입금되면 오늘 장중에 삼)
                self.__dict__["_sv_retry_at"] = self.clock.monotonic() + 300
                sv.skip(day, note, done=False)
            else:
                if sv.st.get("cash"):                 # 다 샀으면 입금 안내는 지운다
                    sv.st["cash"] = None
                sv.skip(day, note)
            self.__dict__["_sv_month_at"] = 0.0       # 오늘 차례가 끝났으니 이번 달 계획·다음 매수 예상을 바로 다시 계산
        except Exception as e:  # noqa: BLE001
            log.exception("saver: %r", e)
            sv.skip(day, f"오류로 오늘은 건너뜀: {e!r}")
        finally:
            sv.busy = False

    async def _saver_buy(self, sym: str, qty: int, ask: float) -> tuple[int, float, float, str]:
        """실거래 시장가 매수 1건. (체결 수량, 평균가, 수수료+세금, 실패 이유). 산 수량은 '사용자 보유분'으로 돌려 봇이 팔지 않게 한다."""
        self.rec.ignore = set(self.rec.ignore) | {sym}
        try:
            try:
                oid = await self.trading.place_order(new_client_id("sav"), sym, Side.BUY, qty, OrderType.MARKET, None)
            except BrokerError as e:
                self.log("warn", f"모으기 주문 거부: {e.code} {e.message}", "save")
                return 0, 0.0, 0.0, f"주문 거부 {e.code}"
            u, st = await self._await_order(oid)
            got = int(getattr(u, "filled_qty", 0) or 0) if u else 0
            if st != OrderState.FILLED:
                try:
                    await self.trading.cancel_order(oid)
                except BrokerError:
                    pass
                try:                                   # 취소 사이에 일부 체결됐을 수 있어 한 번 더 확인
                    u = await self.trading.get_order(oid)
                    got = int(getattr(u, "filled_qty", 0) or 0)
                except BrokerError:
                    pass
                if st is None and u is None:
                    self.log("warn", "모으기: 주문 결과 확인 실패. 오늘은 다시 주문하지 않습니다", "save")
                    self.notifier.fire("SAVE", f"모으기 주문 결과를 확인하지 못했습니다 ({sym} {qty}주). 토스 앱에서 확인해 주세요", 0)
                    return 0, 0.0, 0.0, "결과 확인 실패 (토스 앱에서 확인)"
            if got <= 0:
                return 0, 0.0, 0.0, "체결 안 돼 취소"
            px = u.avg_fill_price or ask
            self.pf.baseline[sym] = self.pf.baseline.get(sym, 0) + got        # 봇이 팔지 않는 보유분으로
            self.db.kv_set(f"{self.day.isoformat()}:baseline", self.pf.baseline)
            return got, px, (u.commission or 0.0) + (u.tax or 0.0), ""
        finally:
            asyncio.get_running_loop().call_later(20, lambda: self.rec.ignore.discard(sym))

    async def my_insight(self, a: dict) -> dict:
        """내 주식 분석: 일봉 차트 지표(바로) + 증권사 목표가 컨센서스(Claude 웹 검색, 하루 한 번·따로 돌려 다음 조회 때 보임)."""
        from execution.stock_insight import consensus, tech
        sym = str(a.get("symbol") or "").strip()
        if not sym:
            return {"ok": False, "msg": "종목이 없습니다"}
        name = self.scanner.name(sym)
        if self.my is not None:
            name = next((r["name"] for r in self.my.rows if r["symbol"] == sym), name)
        cache = self.__dict__.setdefault("_ins_tech", {})
        t, ds = None, []
        hit = cache.get(sym)
        if hit and time.monotonic() - hit[0] < 300:
            t, ds = hit[1], hit[2]
        else:
            try:
                ds = await self.md.get_daily_candles(sym, 200)
                t = tech(ds, self.last_price(sym))
                cache[sym] = (time.monotonic(), t, ds)
            except Exception as e:  # noqa: BLE001
                log.debug("일봉 조회 실패 %s %r", sym, e)
        # 내가 들고 있는 수량·평균단가 (토스에서 직접 산 것 + 봇 보유)
        held = None
        mr = next((r for r in (self.my.rows if self.my is not None else []) if r["symbol"] == sym), None)
        if mr:
            held = {"qty": mr["qty"], "avg": mr["avg"], "cost": mr["avg"] * mr["qty"], "pnl": mr["pnl"], "pct": mr["pct"], "mine": True}
        elif sym in self.pf.positions:
            pp = self.pf.positions[sym]
            held = {"qty": pp.qty, "avg": pp.avg_price, "cost": pp.avg_price * pp.qty, "mine": False}
        rec = None
        if ds:
            try:
                from execution.price_study import recommend
                rows = [dict(r) for r in ds]
                lp = self.last_price(sym)
                if lp and rows:                       # 오늘 봉은 지금 값으로
                    rows[-1]["c"] = lp
                rec = recommend(rows, self.market, getattr(self, "price_study", None), held["avg"] if held else None,
                                held["qty"] if held else None)
            except Exception as e:  # noqa: BLE001
                log.debug("적정가 계산 실패 %s %r", sym, e)
        key = f"insight:{sym}"
        cons = self.db.kv_get(key, None, shared=True)
        today = self.day.isoformat()
        tasks = self.__dict__.setdefault("_ins_tasks", {})
        stale = not cons or cons.get("day") != today or (cons.get("error") and a.get("refresh"))
        if a.get("refresh") and cons and not cons.get("error"):
            stale = True
        running = sym in tasks and not tasks[sym].done()
        if stale and not running:
            claude = getattr(getattr(self, "intel", None), "claude", None)

            async def run(sym=sym, name=name, t=t):
                try:
                    c = await consensus(claude, name, sym, self.market, t)
                except Exception as e:  # noqa: BLE001
                    c = {"error": f"분석 실패 {e!r}"[:120]}
                c["day"] = today
                self.db.kv_set(key, c, shared=True)
            tasks[sym] = asyncio.ensure_future(run())
            running = True
        px = (t or {}).get("price") or self.last_price(sym)
        if cons and cons.get("target_avg") and px:
            cons = {**cons, "upside": cons["target_avg"] / px - 1}
        led = getattr(self, "ledger", None)
        if led is not None and time.time() - float(getattr(led, "at", 0) or 0) > 120 and getattr(self, "ledger_kick", None):
            self.ledger_kick()                       # 방금 토스에서 사고판 것도 곧 보이게
        fills = self.toss_fills(sym, all_bot=True)
        return {"ok": True, "symbol": sym, "name": name, "market": self.market, "tech": t,
                "cons": cons if cons and (cons.get("day") == today or not running) else None, "pending": running,
                "fills": list(reversed(fills[-15:])), "held": held, "rec": rec}

    async def search_stocks(self, q: str) -> dict:
        """종목 검색 (이름·코드). 토스 전 종목 목록을 하루 한 번 받아 둔다."""
        q = q.strip()
        if not q:
            return {"ok": True, "items": []}
        ms = self.__dict__.get("_master")
        today = self.day.isoformat()
        if not ms or ms[0] != today:
            items = []
            exs = ("KOSPI", "KOSDAQ") if self.market == "KR" else ("NASDAQ", "NYSE", "AMEX")
            if isinstance(self.md, TossClient):
                for ex in exs:
                    try:
                        res = await self.md._request("GET", "/api/v1/stocks/all", "STOCK_ALL", params={"market": ex})
                    except Exception as e:  # noqa: BLE001
                        log.debug("종목 목록 실패 %s %r", ex, e)
                        continue
                    for r in res or []:
                        if r.get("symbol") and r.get("name"):
                            items.append((r["symbol"], r["name"], r.get("securityType") or "", ex))
            for s, i in self.scanner.info.items():            # 데모·목록 실패 때도 아는 종목은 찾게
                items.append((s, i.name, getattr(i, "security_type", "") or "", ""))
            seen, uniq = set(), []
            for it in items:
                if it[0] not in seen:
                    seen.add(it[0])
                    uniq.append(it)
            ms = self._master = (today, uniq)
        ql = q.lower().replace(" ", "")
        scored = []
        for s, n, st, ex in ms[1]:
            nl = n.lower().replace(" ", "")
            sl = s.lower()
            if ql == sl or ql == nl:
                k = 0
            elif sl.startswith(ql) or nl.startswith(ql):
                k = 1
            elif ql in nl or ql in sl:
                k = 2
            else:
                continue
            scored.append((k, len(n), s, n, st, ex))
        scored.sort()
        return {"ok": True, "items": [{"symbol": s, "name": n, "type": st, "ex": ex} for _, _, s, n, st, ex in scored[:20]]}

    def toss_fills(self, sym: str, all_bot: bool = False, limit: int = 200) -> list[dict]:
        """토스 주문 내역(설정의 '이번 달 토스 기준'이 10분마다 받음)에서 이 종목 체결. mine=True 는 사용자가 직접 한 것.
        봇 체결은 오늘 것은 장부에 있으니 all_bot 일 때 지난 날 것만."""
        led = getattr(self, "ledger", None)
        if led is None or self.mode != "live":
            return []
        try:
            bot, lane = self.bot_oids()
        except Exception:  # noqa: BLE001
            bot, lane = set(), set()
        day = self.day.isoformat()
        out = []
        for f in (led.st.get("orders") or {}).values():
            if f.get("sym") != sym:
                continue
            try:
                t = datetime.fromisoformat(str(f["at"]).replace("Z", "+00:00"))
            except (TypeError, ValueError, KeyError):
                continue
            mine = f["id"] not in bot and f["id"] not in lane
            if not mine and not (all_bot and t.astimezone(self.tz).date().isoformat() < day):
                continue
            out.append({"ts": int(t.timestamp()), "side": f["side"], "qty": f["qty"], "px": f["px"], "mine": mine,
                        "lane": f["id"] in lane, "at": t.astimezone(self.tz).strftime("%m-%d %H:%M")})
        out.sort(key=lambda x: x["ts"])
        return out[-limit:]

    def note_oid(self, oid, kind: str) -> None:
        """토스 기준 손익을 나눌 때 쓰는 주문번호 기록: kind='lane' (중기 추세·밤사이) / 'bot' (주문 테스트)."""
        if not oid:
            return
        k = f"{kind}_oids"
        ids = list(self.db.kv_get(k, []) or [])
        if oid not in ids:
            self.db.kv_set(k, (ids + [str(oid)])[-3000:])

    def bot_oids(self) -> tuple[set[str], set[str]]:
        """(단타 봇 주문번호, 중기 추세·밤사이 주문번호) — 실거래 장부에서."""
        bot: set[str] = set(self.db.kv_get("bot_oids", []) or [])
        for r in self.db._query("SELECT broker_id, broker_ids FROM orders WHERE mode=?", (self.mode,)):
            if r["broker_id"]:
                bot.add(r["broker_id"])
            try:
                bot |= set(json.loads(r["broker_ids"] or "[]"))
            except (TypeError, ValueError):
                pass
        return bot, set(self.db.kv_get("lane_oids", []) or [])

    async def lane_trade(self, sym: str, side: str, qty: int, ref_px: float, tag: str = "trd",
                         wait_s: float = 30.0) -> tuple[int, float, float, str]:
        """중기 추세 실거래 시장가 1건 (매수·매도). (체결 수량, 평균가, 수수료+세금, 실패 이유).
        산 수량은 단타 봇이 팔지 않는 보유분(baseline)에 넣고, 판 수량은 뺀다."""
        if not isinstance(self.trading, TossClient) or self.mode != "live":
            return 0, 0.0, 0.0, "실거래가 아님"
        sd = Side.BUY if side == "BUY" else Side.SELL
        if sd == Side.BUY and self.live_locked():
            return 0, 0.0, 0.0, LOCK_REASON
        if sym in self.pf.positions or self.om.active_order(sym) is not None:
            return 0, 0.0, 0.0, "단타가 같은 종목을 거래 중"
        self.rec.ignore = set(self.rec.ignore) | {sym}
        try:
            try:
                oid = await self.trading.place_order(new_client_id(tag), sym, sd, qty, OrderType.MARKET, None)
                if tag != "my":                      # '내 주식' 손절은 사용자 매매로 센다
                    self.note_oid(oid, "lane")
            except BrokerError as e:
                self.log("warn", f"중기 추세 주문 거부: {sym} {e.code} {e.message}", "save")
                return 0, 0.0, 0.0, f"주문 거부 {e.code}"
            u, st = await self._await_order(oid, timeout=wait_s)   # 단일가 주문은 단일가가 끝날 때까지 기다림
            got = int(getattr(u, "filled_qty", 0) or 0) if u else 0
            if st != OrderState.FILLED:
                try:
                    await self.trading.cancel_order(oid)
                except BrokerError:
                    pass
                try:
                    u = await self.trading.get_order(oid)
                    got = int(getattr(u, "filled_qty", 0) or 0)
                except BrokerError:
                    pass
                if st is None and u is None:
                    self.notifier.fire("SAVE", f"중기 추세 주문 결과를 확인하지 못했습니다 ({sym} {qty}주). 토스 앱에서 확인해 주세요", 0)
                    return 0, 0.0, 0.0, "결과 확인 실패 (토스 앱에서 확인)"
            if got <= 0:
                return 0, 0.0, 0.0, "체결 안 돼 취소"
            px = u.avg_fill_price or ref_px
            cur = self.pf.baseline.get(sym, 0)
            self.pf.baseline[sym] = cur + got if sd == Side.BUY else max(0, cur - got)
            self.db.kv_set(f"{self.day.isoformat()}:baseline", self.pf.baseline)
            return got, px, (u.commission or 0.0) + (u.tax or 0.0), ""
        finally:
            asyncio.get_running_loop().call_later(20, lambda: self.rec.ignore.discard(sym))

    async def save_config(self, arg) -> dict:
        sv = self.saver
        if sv is None:
            return {"ok": False, "msg": "국내 시장에서만 쓸 수 있습니다"}
        arg = arg if isinstance(arg, dict) else {}
        if arg.get("reset"):
            return {**sv.reset(), "save": sv.view()}
        from execution.saver import PRESETS

        async def name_of(sym):
            if sym in PRESETS:
                return PRESETS[sym], None
            try:
                info = await self.md.get_stocks([sym])
            except BrokerError as e:
                return None, f"종목을 확인하지 못했습니다: {e.code}"
            return (info[sym].name, None) if sym in info else (None, f"종목을 찾을 수 없습니다 ({sym})")
        sym, name, basket = arg.get("symbol"), None, arg.get("basket")
        if sym is not None:
            sym = str(sym).strip().upper()
            if not (sv.item(sym) and len(sv.active()) == 1 and sv.active()[0]["symbol"] == sym):
                name, err = await name_of(sym)
                if err:
                    return {"ok": False, "msg": err}
            else:
                sym = None                                   # 이미 그 종목 하나만 → 바꿀 것 없음
        if basket:
            for b in basket:
                b["symbol"] = str(b.get("symbol", "")).strip().upper()
                if not b.get("name"):
                    b["name"], err = await name_of(b["symbol"])
                    if err:
                        return {"ok": False, "msg": err}
        res = sv.configure(on=arg.get("on"), symbol=sym, amount=arg.get("amount"), name=name, basket=basket,
                           auto=arg.get("auto"), manual=bool(arg.get("manual")) or None)
        if res.get("ok"):
            if arg.get("plan"):
                sv.st["plan_from"] = str(arg["plan"])[:80]
                sv.save()
            if arg.get("auto") is True:                 # '자동'으로 되돌리면 지금 바로 자동 금액으로 맞춘다 (main 이 연결)
                cb = getattr(self, "saver_auto_cb", None)
                if cb is not None:
                    try:
                        cb()
                    except Exception:  # noqa: BLE001
                        first_warn(log, "모으기 자동 금액 계산 실패")
            self.__dict__["_sv_month_at"] = 0.0         # 이번 달 계획·다음 매수 예상을 바로 다시 계산
            v = sv.view()
            mix = " · ".join(f"{i['name']} {i['weight'] * 100:.0f}%" for i in v["basket"] if i["weight"] > 0)
            how = " (직접 정함)" if v.get("manual") else " (자동)" if v.get("auto") else ""
            self.log("info", f"모으기 설정: {'켜짐' if v['on'] else '꺼짐'} · {mix} · 하루 {fmt_money(self.market, v['amount'])}{how}", "save")
            res["save"] = v
        return res

    async def reset_paper(self, keep_saver: bool = True) -> dict:
        """페이퍼(가상) 매매를 처음부터: 가상 보유·주문·매매 기록·오늘 손익·손실 한도 상태를 지우고 운용 금액으로 다시 시작.
        실거래 기록은 지우지 않는다 (실거래 모드에서는 거부)."""
        if self.mode not in ("paper", "demo") or self.paper is None:
            return {"ok": False, "msg": "페이퍼 모드에서만 초기화할 수 있습니다. 실거래 기록은 지우지 않습니다"}
        if any(p.exiting for p in self.pf.positions.values()):
            return {"ok": False, "msg": "가상 보유 종목을 정리하는 중입니다. 잠시 뒤 다시 눌러 주세요"}
        n_pos = len(self.pf.positions)
        # 주문·보유 (모두 가상이라 그대로 지운다)
        for d in (self.om.orders, self.om.by_broker, self.om.active_by_symbol, self.om._fills, self.om._stop_for):
            d.clear()
        p = self.paper
        p.orders.clear(); p.holdings.clear(); p.conditionals.clear(); p.halted.clear()
        p.cash = float(self.s.risk.capital)
        self.pf.positions.clear(); self.pf.trades.clear(); self.pf._exit_acc.clear()
        self.pf.realized_today = 0.0
        self.pf.baseline = {}
        # 손실 한도·진입 횟수·성적 감속
        from execution.risk_manager import KillState
        self.risk.kill = KillState()
        self.risk.entries_today = {}
        self.risk.paused_until, self.risk.pause_reason = None, ""
        self._kill_handled = False
        self._cat_ids.clear(); self._entry_meta.clear()
        res = self.db.reset_mode(keep_kv=(("saver",) if keep_saver else ()) + ("shadow_running", "shadow_capital", "fill_model"))
        if self.saver is not None and not keep_saver:
            self.saver.reset()
            self.saver.configure(on=False)
        try:
            self._update_governor()
        except Exception as e:  # noqa: BLE001
            log.debug("governor after reset: %r", e)
        self._persist_state()
        self.log("warn", f"페이퍼 기록을 초기화했습니다: 매매 기록 {res['trades']}건, 가상 보유 {n_pos}종목 삭제 · "
                         f"운용 금액 {fmt_money(self.market, p.cash)}(으)로 다시 시작", "engine")
        self.events.publish("state", self.snapshot(light=True))
        return {"ok": True, "trades": res["trades"], "positions": n_pos, "cash": p.cash}

    async def command(self, cmd: str, arg=None) -> dict:
        if cmd == "test_order":
            return await self.test_order(arg)
        if cmd == "reset_paper":
            return await self.reset_paper(keep_saver=not (isinstance(arg, dict) and arg.get("saver")))
        if cmd == "save_config":
            return await self.save_config(arg)
        if cmd == "unblock":
            return self.unblock(str(arg or ""))
        if cmd in ("my_insight", "analyze"):
            return await self.my_insight(arg if isinstance(arg, dict) else {"symbol": str(arg or "")})
        if cmd == "search":
            return await self.search_stocks(str((arg or {}).get("q", "") if isinstance(arg, dict) else arg or ""))
        if cmd == "my_hide":
            if self.my is None:
                return {"ok": False, "msg": "실거래에서만 쓸 수 있습니다"}
            a = arg if isinstance(arg, dict) else {"symbol": str(arg or "")}
            return self.my.hide(str(a.get("symbol", "")), bool(a.get("hide", True)))
        if cmd in ("my_sell", "my_hold", "my_stop"):
            if self.my is None:
                return {"ok": False, "msg": "실거래에서만 쓸 수 있습니다"}
            a = arg if isinstance(arg, dict) else {"symbol": str(arg or "")}
            if cmd == "my_sell":
                try:
                    frac = min(1.0, max(0.0, float(a.get("frac", 1.0))))
                except (TypeError, ValueError):
                    frac = 1.0
                r = await self.my.sell(str(a.get("symbol", "")), frac or 1.0)
                if r.get("ok"):
                    self.notifier.fire("FILL", f"[{self.prof.label}] 내 주식 매도 체결 (화면에서)\n{r['msg']}", 0)
                return r
            if cmd == "my_hold":
                k = str(a.get("kind") or "stop")
                return self.my.hold(str(a.get("symbol", "")), k if k in ("up", "sig") else "stop")
            try:
                return self.my.set_pct(str(a.get("key") or "stop_pct"), float(a.get("pct", 0.1)), a.get("symbol") or None)
            except (TypeError, ValueError):
                return {"ok": False, "msg": "값이 올바르지 않습니다"}
        if cmd == "refresh_account":
            ev = self.__dict__.get("_acct_wake")
            if ev is not None:
                ev.set()
            self._hold_at = -1e9                     # 보유 평가액도 같이
            return {"ok": True, "msg": "토스 잔고를 다시 읽는 중"}
        if cmd in ("halt", "pause", "unhalt", "resume") and self.shadow:
            self.risk.manual_pause = False
            return {"ok": False, "msg": "페이퍼는 항상 자동 매매로 돌아갑니다 (알고리즘 개선용 기록). 실거래는 실거래 화면에서 따로 켜고 끕니다"}
        if cmd in ("halt", "pause"):
            self.risk.manual_pause = True
            if self.shadow:
                self.db.kv_set("shadow_running", False)
            else:
                self.db.kv_set("user_halt", True, shared=True)
                self.db.kv_set(f"resume_running:{self.market}", False, shared=True)   # 정지를 눌렀으면 재시작 이어가기 취소
                self.db.kv_set(f"user_run:{self.market}", False, shared=True)
            await self.om.cancel_all(Purpose.ENTRY, "킬스위치")
            self.log("warn", "자동 매매 정지: 신규 진입을 멈추고 미체결 매수를 취소했습니다. 보유 종목은 손절·익절 규칙대로 관리합니다")
            self.notifier.fire("HALT", f"[{self.prof.label}] 자동 매매를 정지했습니다", 0)
        elif cmd == "set_capital":
            try:
                if arg == "auto":                     # 모두 자동: 단타·동전주·코인·장기 모으기 운용 금액을 한 번에 (main 이 연결)
                    cb = getattr(self, "auto_all_cb", None)
                    return cb() if cb is not None else self.set_capital("max")
                return self.set_capital(arg if arg == "max" else float(arg))
            except (TypeError, ValueError):
                return {"ok": False, "msg": "숫자를 입력하세요"}
        elif cmd in ("unhalt", "resume"):
            self.risk.manual_pause = False
            if self.shadow:
                self.db.kv_set("shadow_running", True)
            else:
                self.db.kv_set("user_halt", False, shared=True)
                self.db.kv_set(f"user_run:{self.market}", True, shared=True)          # 다음에 켤 때도 실행 상태로
            self.log("info", "페이퍼 자동 매매 시작 (실거래와 따로)" if self.shadow else "자동 매매 시작")
            self.notifier.fire("HALT", f"[{self.prof.label}] 자동 매매를 시작했습니다", 0)
        elif cmd == "close_all":
            await self.om.cancel_all(Purpose.ENTRY, "포지션 종료")
            n = 0
            for sym, p in list(self.pf.positions.items()):
                if not p.exiting:
                    p.exiting = True
                    n += 1
                    spawn(self._exit(sym, p.qty, ExitReason.MANUAL, "포지션 종료"))
            self.log("warn", f"포지션 종료: {n}종목 시장가 정리")
        elif cmd == "arm":
            if self.mode != "live":
                return {"ok": False, "msg": "실거래 모드가 아닙니다"}
            self.risk.armed = True
            self.log("warn", "실거래 시작 — 이제 실제 주문이 나갑니다")
            self.notifier.fire("ARM", "실거래가 시작됐습니다", 0)
        elif cmd == "disarm":
            self.risk.armed = False
            self.log("info", "실거래 대기 상태로 전환 (신규 진입 중지)")
        elif cmd == "panic":
            self.risk.trigger_kill("수동 패닉 버튼")
            self._kill_handled = False
            await self._handle_kill()
        elif cmd == "close":
            sym = str(arg)
            p = self.pf.positions.get(sym)
            if not p:
                return {"ok": False, "msg": "이미 청산됐거나 보유하지 않은 종목입니다"}
            p.exiting = True
            await self._exit(sym, p.qty, ExitReason.MANUAL, "수동 청산")
            if self.om.active_order(sym) is None and sym in self.pf.positions:
                return {"ok": False, "msg": "청산 주문이 거부됐습니다. 활동 기록을 확인해 주세요"}
        elif cmd == "close_part":                     # 텔레그램 '인버스 절반 매도' 같은 일부 청산
            a = arg if isinstance(arg, dict) else {}
            sym = str(a.get("symbol") or "")
            p = self.pf.positions.get(sym)
            if not p:
                return {"ok": False, "msg": "이미 청산됐거나 보유하지 않은 종목입니다"}
            q = max(1, min(int(a.get("qty") or 0), p.qty))
            if q >= p.qty:
                p.exiting = True
            await self._exit(sym, q, ExitReason.MANUAL, f"수동 일부 청산 {q}/{p.qty}주" if q < p.qty else "수동 청산")
            if self.om.active_order(sym) is None and self.pf.positions.get(sym) is p and p.qty > 0 and q >= p.qty:
                return {"ok": False, "msg": "청산 주문이 거부됐습니다. 활동 기록을 확인해 주세요"}
            return {"ok": True, "msg": f"{self.scanner.name(sym)} {q}주 청산 주문을 냈습니다"}
        elif cmd == "reset_kill":
            if self.mode == "live":
                return {"ok": False, "msg": "실거래 모드에서는 당일 킬 스위치를 해제할 수 없습니다"}
            self.risk.kill = type(self.risk.kill)()
            self._kill_handled = False
            self.log("info", "킬 스위치 해제 (데모/페이퍼)")
        elif cmd == "select":
            a = arg if isinstance(arg, dict) else {"symbol": arg}
            self.selected = str(a.get("symbol") or "") or None
            tf = str(a.get("tf") or "1m")
            if self.selected and tf != "1m" and tf in TF_SEC:
                try:
                    return {"ok": True, "chart": await asyncio.wait_for(self.chart_tf(self.selected, tf), 15.0)}
                except Exception as e:  # noqa: BLE001
                    log.debug("봉 조회 실패 %s %s %r", self.selected, tf, e)
                    return {"ok": False, "msg": "차트를 불러오지 못했습니다"}
            if self.selected:
                ch = self.chart(self.selected)
                if not ch["bars"]:
                    # 실시간 봉이 없으면(장 전·첫 실행) 토스 분봉을 받아 바로 돌려준다. 예전엔 나중에 화면으로 보냈는데
                    # 첫 실행 때 화면 연결이 늦으면 그 소식을 놓쳐 차트가 빈 채로 남았다
                    try:
                        h = await asyncio.wait_for(self._chart_history(self.selected), 5.0)
                    except (asyncio.TimeoutError, Exception):  # noqa: BLE001
                        h = None
                    if h:
                        ch = h
                return {"ok": True, "chart": ch}
        else:
            return {"ok": False, "msg": f"알 수 없는 명령 {cmd}"}
        self._persist_state()
        if cmd in ("unhalt", "resume") and self.live_locked():
            return {"ok": True, "locked": True,
                    "msg": "실거래 잠금 중이라 실제로는 사지 않습니다. 실제 보유 관리와 가상 매매만 합니다"}
        return {"ok": True}

    def settings_view(self) -> dict:
        out = {}
        for key in self.s.EDITABLE:
            sec, attr = key.split(".")
            out[key] = getattr(getattr(self.s, sec), attr)
        return out

    # ------------------------------------------------------------------ 스냅샷
    async def _account_loop(self) -> None:
        """실제 토스 계좌 주문가능금액과 환율을 주기적으로 조회 (화면 표시·운용 금액 확인용)."""
        if not isinstance(self.md, TossClient):
            return
        while self.shadow and not self.lane_live:
            # 실거래 옆 페이퍼: 계좌는 조회하지 않는다. 환율만 실거래 엔진 값을 빌리고, 주문가능은 가상 현금
            peer = self.peer
            if peer is not None:
                self.fx_krw = peer.fx_krw or self.fx_krw
            self.account = {"buying_power": float(self.paper.cash) if self.paper is not None else None,
                            "currency": self.prof.currency, "virtual": True, "at": self.clock.now().isoformat(), "error": ""}
            await asyncio.sleep(5)
        while True:
            try:
                bp = await self.md.get_buying_power(market=self.market)
                old_bp = self.account.get("buying_power")
                if old_bp is not None and bp is not None and abs(bp - old_bp) > max(1.0, abs(old_bp) * 0.01):
                    self.log("info", f"토스 주문가능 변경: {fmt_money(self.market, old_bp)} → {fmt_money(self.market, bp)}", "account")
                    self._cash_changed = True                # 아래에서 계좌 값을 바꾼 뒤 자금 배분을 바로 다시 본다
                keep = {k: v for k, v in self.account.items() if k.startswith("stock_")}   # 5분마다 받는 보유 평가액은 유지
                self.account = {**keep, "buying_power": bp, "currency": self.prof.currency,
                                "at": self.clock.now().isoformat(), "error": ""}
                self._apply_capital_cap(bp)
                if getattr(self, "_cash_changed", False):
                    self._cash_changed = False
                    if self.on_cash_changed is not None:      # 입금·환전 직후 '채우기' 알림이 5분 동안 남지 않게
                        self.on_cash_changed()
            except BrokerError as e:
                self.account = {**self.account, "error": e.code}
            except Exception as e:  # noqa: BLE001
                self.account = {**self.account, "error": repr(e)[:80]}
            if self.market == "US":
                try:
                    self.fx_krw = await self.md.get_exchange_rate("USD", "KRW") or self.fx_krw
                    if self.fx_krw:          # 거래일별 환율 (미국 주식 양도차익을 원화로 셀 때)
                        self.db.kv_set(f"fx:{self.day.isoformat()}", round(float(self.fx_krw), 2), shared=True)
                except Exception:  # noqa: BLE001
                    pass
            gap = 60 if (self.my is not None and self._is_market_hours()) else 300    # 내 주식 손절 확인은 장중 1분마다
            if time.monotonic() - getattr(self, "_hold_at", -1e9) >= gap:     # 실제 계좌 보유 평가액 (읽기만)
                self._hold_at = time.monotonic()
                try:
                    holds = await self.md.get_holdings(market=self.market)
                    self.account = {**self.account, **self._holdings_value(holds)}
                    if self.my is not None:
                        self.my.refresh(holds)
                        await self.my.check()
                except Exception as e:  # noqa: BLE001
                    log.debug("보유 종목 평가 조회 실패: %r", e)
            # 1분마다 (입금·환전이 장 밖에서도 바로 보이게). '토스 주문가능'을 누르면 바로 다시 읽는다
            self._acct_wake = self.__dict__.get("_acct_wake") or asyncio.Event()
            try:
                await asyncio.wait_for(self._acct_wake.wait(), timeout=60)
            except asyncio.TimeoutError:
                pass
            self._acct_wake.clear()

    def _holdings_value(self, holds) -> dict:
        """계좌의 보유 종목 평가액 (봇이 산 것 · 장기 모으기 · 그 밖에 직접 산 것). 운용 금액 제안의 '내 자산'에 쓴다."""
        bot = set(self.pf.positions)
        saver = {i["symbol"] for i in (self.saver.view().get("basket") or [])} if self.saver is not None else set()
        out = {"stock_value": 0.0, "stock_bot": 0.0, "stock_saver": 0.0, "stock_trend": 0.0, "stock_other": 0.0, "stock_n": 0,
               "stock_holds": {}, "stock_at": self.clock.now().isoformat(),   # 종목별 (수량, 지금가, 평균단가): 전체 자산 기록용
               "stock_cash": self.account.get("buying_power")}                 # 같은 순간의 현금 (보유와 짝을 맞춰 입출금 추정이 흔들리지 않게)
        for h in holds:
            v = (h.last_price or h.avg_price) * h.qty
            if v <= 0:
                continue
            out["stock_holds"][h.symbol] = (h.qty, h.last_price or h.avg_price, h.avg_price)
            out["stock_value"] += v
            out["stock_n"] += 1
            key = ("stock_bot" if h.symbol in bot else "stock_saver" if h.symbol in saver
                   else "stock_trend" if h.symbol in self.trend_syms else "stock_other")
            out[key] += v
        return out

    def _avail_capital(self, bp: float) -> float:
        """봇이 굴릴 수 있는 최대 금액: 실거래는 주문가능 + 봇이 산 종목 평가액, 페이퍼는 실제 주문가능."""
        if self.mode == "live":
            held = sum((p.last_price or p.avg_price) * p.qty for p in self.pf.positions.values())
            keep = (bp + held) * float(getattr(self.s.risk, "cash_keep_pct", 0.0) or 0.0) if self.s.risk.capital_max else 0.0
            bp = max(0.0, bp - float(self.cash_reserve() or 0.0) - float(self.trend_reserve() or 0.0) - keep)   # 동전주·중기 추세 몫 · 남겨 둘 현금은 빼고
            return bp + held
        return bp

    def _apply_capital_cap(self, bp: float) -> None:
        avail = self._avail_capital(bp)
        if self.mode != "live":
            # 페이퍼는 가상 자금이라 운용 금액이 실제 주문가능보다 커도 된다 ('최대'만 주문가능을 따라감)
            if self.s.risk.capital_max and avail > 0 and not self.pf.positions:
                self.s.risk.capital = avail
            self.risk.avail_capital = None
            self.risk.capital_override = None
            return
        self.risk.avail_capital = avail
        if self.s.risk.capital_max and avail > 0 and not self.pf.positions:
            # '최대' 설정: 보유 종목이 없을 때 주문가능 전액으로 맞춘다 (장중 보유 중엔 기준을 흔들지 않음)
            self.s.risk.capital = avail
        cap = float(self.s.risk.capital)
        self.risk.capital_override = avail if 0 < avail < cap else None

    def _capital_auto(self) -> str:
        """화면 '자동' 표시: 단타는 주문가능 전액 따라감, 동전주는 총자산 비율(직접 정하지 않았을 때)."""
        if self.s.risk.capital_max:
            k = float(getattr(self.s.risk, "cash_keep_pct", 0.0) or 0.0)
            return f"주문가능을 따라감 · 현금 {k * 100:.0f}% 남김" if k > 0 else "주문가능 전액을 따라감"
        if self.variant == "penny" and not self.db.kv_get("lane_manual_capital"):
            return "총자산의 5%를 따라감"
        return ""

    def set_capital(self, amount) -> dict:
        if self.shadow:
            r = self._set_shadow_capital(amount)
            if self.variant == "penny" and r.get("ok"):
                self.db.kv_set("lane_manual_capital", True)      # 직접 정한 금액은 총자산 비율로 다시 덮지 않는다
            return r
        from config.settings import ENV_PATH, set_env_value
        mkey = "RISK_CAPITAL_MAX" if self.market == "KR" else "US_RISK_CAPITAL_MAX"
        bp = self.account.get("buying_power")
        if amount == "max":
            if bp is None:
                return {"ok": False, "msg": "토스 주문가능금액을 아직 못 받았습니다. 잠시 뒤 다시 눌러 주세요"}
            self.s.risk.capital_max = True
            set_env_value(ENV_PATH, mkey, "true")
            self.s.risk.capital = self._avail_capital(bp)
            self._apply_capital_cap(bp)
            self.log("info", f"운용 금액을 자동으로 정했습니다: 주문가능에서 현금 {self.s.risk.cash_keep_pct * 100:.0f}% 를 남긴 금액 "
                             f"(지금 {fmt_money(self.market, self.s.risk.capital)}, 조회할 때마다 따라감)")
            return {"ok": True}
        amount = float(amount)
        if not math.isfinite(amount) or amount <= 0:          # 'nan'·'inf' 글자도 float 로는 읽힌다 → 금액으로 받지 않는다
            return {"ok": False, "msg": "운용 금액은 0보다 커야 합니다"}
        self.s.risk.capital_max = False
        set_env_value(ENV_PATH, mkey, "false")
        if bp is not None and self.mode == "live":
            avail = self._avail_capital(bp)
            if amount > avail + 1e-9:
                return {"ok": False, "msg": f"토스 주문가능금액 {fmt_money(self.market, avail)} 보다 크게 정할 수 없습니다"}
        self.s.risk.capital = float(amount)
        self.risk.capital_override = None
        self.db.kv_set(f"cap_changed_at:{self.market}", time.time(), shared=True)   # 바꾼 뒤 3일은 '올리기' 제안을 쉰다
        if bp is not None:
            self._apply_capital_cap(bp)
        key = "RISK_CAPITAL" if self.market == "KR" else "US_RISK_CAPITAL"
        v = round(float(amount), 2)
        set_env_value(ENV_PATH, key, str(int(v)) if v == int(v) else str(v))
        if self.paper is not None and not self.pf.positions and not self.om.active_orders():
            self.paper.cash = float(amount)
        self.log("info", f"운용 금액을 {fmt_money(self.market, amount)}(으)로 바꿨습니다")
        return {"ok": True}

    def _set_shadow_capital(self, amount) -> dict:
        """실거래 옆 페이퍼의 가상 운용 금액: 설정 파일(.env)이 아니라 페이퍼 기록에만 저장 (실거래 금액은 그대로)."""
        if amount == "max":
            return {"ok": False, "msg": "페이퍼는 실제 주문가능과 따로 돌아갑니다. 금액을 직접 넣어 주세요"}
        amount = float(amount)
        if not math.isfinite(amount) or amount <= 0:          # 'nan'·'inf' 글자도 float 로는 읽힌다 → 금액으로 받지 않는다
            return {"ok": False, "msg": "운용 금액은 0보다 커야 합니다"}
        self.s.risk.capital_max = False
        self.s.risk.capital = amount
        self.risk.capital_override = None
        self.db.kv_set("shadow_capital", amount)
        if self.paper is not None and not self.pf.positions and not self.om.active_orders():
            self.paper.cash = amount
        self.log("info", f"페이퍼 운용 금액을 {fmt_money(self.market, amount)}(으)로 바꿨습니다 (실거래 금액은 그대로)")
        return {"ok": True}

    def chart(self, sym: str, all_fills: bool = False) -> dict:
        """차트 데이터 + 이 종목의 매수·매도 체결 위치와 거래 기록.
        봇 체결은 오늘 장부에서, 사용자가 토스에서 직접 한 체결(12-11 요청)은 토스 주문 내역에서.
        all_fills: 다른 봉(여러 날)일 때 지난 날 봇 체결도 토스 주문 내역에서 함께."""
        p = self.candles.chart_payload(sym)
        day = self.day.isoformat()
        p["fills"] = []
        for f in self.db.fills_for_symbol(day, sym):
            try:
                ts = int(datetime.fromisoformat(f["updated_at"]).timestamp())
            except (TypeError, ValueError):
                continue
            p["fills"].append({"ts": ts, "side": f["side"], "purpose": f["purpose"], "reason": f["exit_reason"],
                               "qty": f["filled_qty"], "px": f["avg_fill_price"]})
        p["fills"] += self.toss_fills(sym, all_bot=all_fills)
        p["trades"] = [t for t in self.db.trades_for_day(day) if t["symbol"] == sym]
        p["name"], p["en"] = self.scanner.name(sym), self.scanner.en_name(sym)
        try:                                            # 차트 가격표 옆 '1틱' 표시용 (호가 단위)
            from core.ticks import is_us, tick_size
            last = (p.get("bars") or [{}])[-1].get("c") or self.last_price(sym) or 0
            kr = self.s.market == "KR"                  # 종목 코드 모양이 아니라 이 엔진의 시장으로 (데모 국내 종목이 '$0.01'로 나옴)
            st = self.scanner.security_type(sym)
            if kr and is_us(st):
                st = "STOCK"
            p["tick"] = tick_size(float(last), st) if last else None
            p["tick_text"] = (f"{p['tick']:,.0f}원" if kr else f"${p['tick']:g}") if p["tick"] else None
        except Exception:  # noqa: BLE001
            p["tick"] = None
        return p

    async def chart_tf(self, sym: str, tf: str) -> dict:
        """1분봉 말고 다른 봉 (3·5·15·30·60분, 일봉). 분봉은 토스 1분봉을 여러 쪽 받아 묶는다 (최대 2,000개, 1분 캐시)."""
        sec = TF_SEC[tf]
        off = self._utc_off()
        bars: list[dict] = []
        if tf == "1d":
            rows = await self.md.get_daily_candles(sym, 200)
            for r in rows:
                d = r["t"]
                bars.append({"t": int(d.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()),
                             "o": r["o"], "h": r["h"], "l": r["l"], "c": r["c"], "v": r.get("v", 0), "closed": True})
        else:
            rows = await self._minutes(sym, min(2000, sec // 60 * 150))
            cur = None
            day_cv = day_ca = 0.0
            last_day = None
            for r in rows:
                t = int(r["t"].timestamp())
                b0 = (t + off) // sec * sec - off
                dkey = (t + off) // 86400
                if dkey != last_day:
                    day_cv = day_ca = 0.0
                    last_day = dkey
                day_cv += r["v"]
                day_ca += r["v"] * r["c"]
                vw = day_ca / day_cv if day_cv else r["c"]
                if cur is None or cur["t"] != b0:
                    cur = {"t": b0, "o": r["o"], "h": r["h"], "l": r["l"], "c": r["c"], "v": r["v"], "closed": True, "vw": vw}
                    bars.append(cur)
                else:
                    cur["h"], cur["l"] = max(cur["h"], r["h"]), min(cur["l"], r["l"])
                    cur["c"], cur["v"], cur["vw"] = r["c"], cur["v"] + r["v"], vw
        lp = self.last_price(sym)
        if bars and lp:                                    # 실시간 시세가 있으면 마지막 봉에 반영
            b = bars[-1]
            b["c"], b["h"], b["l"] = lp, max(b["h"], lp), min(b["l"], lp)
        p = self.chart(sym, all_fills=True)
        p.update(bars=bars, tf=tf, history=False, vwap=(bars[-1].get("vw") if bars else None))
        return p

    async def _minutes(self, sym: str, n: int) -> list[dict]:
        """토스 1분봉 n개 (오래된 → 최근). 같은 종목은 60초 동안 다시 받지 않는다."""
        cache = self.__dict__.setdefault("_min_cache", {})
        hit = cache.get(sym)
        if hit and time.monotonic() - hit[0] < 60 and len(hit[1]) >= n:
            return hit[1][-n:]
        out: list[dict] = []
        before = None
        while len(out) < n:
            rows = await self.md.get_candles_1m(sym, 200, before=before)
            rows = [r for r in rows if not out or r["t"] < out[0]["t"]]
            if not rows:
                break
            out = rows + out
            before = rows[0]["t"]
            if len(rows) < 150:                            # 더 이전 자료가 없음
                break
        cache[sym] = (time.monotonic(), out)
        if len(cache) > 30:
            cache.pop(next(iter(cache)))
        return out[-n:]

    def _utc_off(self) -> int:
        try:
            now = datetime.now(self.tz)
            return int(now.utcoffset().total_seconds()) if now.utcoffset() else 32400
        except Exception:  # noqa: BLE001
            return 32400

    async def _chart_history(self, sym: str) -> dict | None:
        """장 마감 뒤 등 실시간 봉이 없을 때: 토스에서 그날 1분봉을 받아 차트만 그린다 (매매에는 안 씀)."""
        if not isinstance(self.md, TossClient):
            return
        try:
            rows = await self.md.get_candles_1m(sym, 200)
            rows2 = await self.md.get_candles_1m(sym, 200, before=rows[0]["t"] - timedelta(minutes=1)) if rows else []
        except Exception:  # noqa: BLE001
            return
        rows = rows2 + rows
        if not rows:
            return
        last_day = rows[-1]["t"].date()
        rows = [r for r in rows if r["t"].date() == last_day]
        cv = ca = 0.0
        bars = []
        for r in rows:
            cv += r["v"]
            ca += r["v"] * r["c"]
            bars.append({"t": int(r["t"].timestamp()), "o": r["o"], "h": r["h"], "l": r["l"], "c": r["c"],
                         "v": r["v"], "closed": True, "vw": (ca / cv) if cv else r["c"]})
        p = self.chart(sym)
        p.update(bars=bars, history=True, vwap=bars[-1]["vw"] if bars else None)
        if self.selected == sym:
            self.events.publish("chart", p)
        return p

    def _save_watch(self) -> None:
        """마지막 감시 종목표를 1분에 한 번 저장 (장 마감·재시작 후에도 보여주기)."""
        if not self.scanner.watch or self.clock.monotonic() - self._watch_saved < 60:
            return
        self._watch_saved = self.clock.monotonic()
        items = []
        for w in self.scanner.watch.values():
            d = w.to_dict()
            d["price"] = self.last_price(w.symbol) or w.price
            d["en"] = self.scanner.en_name(w.symbol)
            items.append(d)
        self._last_watch = {"at": self.clock.now().isoformat(), "items": items}
        self.db.kv_set("last_watch", self._last_watch)

    def snapshot(self, light: bool = False) -> dict:
        now = self.clock.now()
        watch = []
        for w in self.scanner.watch.values():
            px = self.last_price(w.symbol) or w.price
            base = w.price / (1 + w.change) if w.price and w.change > -1 else 0
            ser = self.candles.series.get(w.symbol)
            d = w.to_dict()
            d["en"] = self.scanner.en_name(w.symbol)
            d.update({"price": px, "change": (px / base - 1) if base else w.change,
                      "vwap": ser.vwap if ser and ser.cum_vol else w.vwap,
                      "rvol": (ser.rvol(now) if ser else None) or w.rvol,
                      "block": self.scanner.entry_block_reason(w.symbol, now) or self.regime.symbol_blocked(w.symbol)})
            fv = self._flow_view(w.symbol)
            if fv:
                d["flow"] = fv
            mv = self.intel.view(w.symbol) if self.intel is not None else None
            if mv:
                d["mat"] = mv
            if not d["block"] and ser is not None and ser.seeded and not w.held:
                try:
                    d["wait"] = self.strategy.waiting_for(w.symbol, ser)
                except Exception:  # noqa: BLE001
                    d["wait"] = ""
            watch.append(d)
        try:
            sit = self.situation(watch, now)
            self._sit_head = sit["head"]
            try:
                sit["story"] = self.narrative(sit, now)
            except Exception as e:  # noqa: BLE001
                log.debug("narrative: %r", e)
        except Exception as e:  # noqa: BLE001
            log.debug("situation: %r", e)
            sit = None
        watch_at = None
        if not watch and self._last_watch and self.phase not in (Phase.TRADING, Phase.OPENING, Phase.NO_NEW_ENTRY):
            watch_at = self._last_watch.get("at")
            watch = [{**d, "block": "", "stale": True} for d in self._last_watch.get("items", [])]
        conn = self.md.conn
        snap = {
            "mode": self.mode, "market": self.market, "market_label": self.prof.label, "shadow": self.shadow,
            "variant": self.variant, "cand": self.cand,
            "entry_until": self.s.strategy.entry_window_end or self.s.schedule.entry_cutoff,
            "autoblock": getattr(self, "autoblock_view", []), "events": self._events_view(),
            "currency": self.prof.currency, "decimals": self.prof.decimals,
            "utc_offset": int(now.utcoffset().total_seconds()) if now.utcoffset() else 32400,
            "now": now.isoformat(), "phase": self.phase.value, "phase_label": self.phase.label,
            "next_open": self.schedule.next_open(now).isoformat(),
            "close_at": datetime.combine(now.date(), self.schedule.close_t, tzinfo=now.tzinfo).isoformat(),
            "risk": {**self.risk.to_dict(), "capital_auto": self._capital_auto()}, "regime": {**self.regime.to_dict(), "inverse": self._inverse_view(now)},
            "save": self.saver.view() if self.saver is not None else None,
            "my": self.my.view() if self.my is not None else None,
            "toss_month": self.toss_month, "live_lock": live_lock().view(),
            "positions": [{**p.to_dict(now), "en": self.scanner.en_name(p.symbol)} for p in self.pf.positions.values()],
            "orders": [o.to_dict() for o in self.om.active_orders()],
            "watch": watch, "watch_at": watch_at,
            "near": {"by": dict(self._near) if self._near_day == self.day else {}, "last": self._near_last[:5],
                     "ko": getattr(self.strategy, "MISS_KO", {})},
            "account": self.account, "fx_krw": self.fx_krw, "fund": self.fund_view(), "cap_advice": self.capital_advice(), "sit": sit,
            "toss": self.md.status() if isinstance(self.md, TossClient) else {"state": "demo", "label": "데모 · 토스 미연결"},
            "conn": {"connected": conn.connected, "reconnects": conn.reconnects, "last_error": conn.last_error,
                     "subscribed": len(conn.subscribed),
                     "ip_blocked": getattr(self.md, "ip_blocked", False)},
            "selected": self.selected, "status": self.status_msg,
            "time_cut_min": self.s.risk.time_cut_min,
            "auto": {"label": self.auto_label(), "trade": self.s.wf_trade,
                     "tuning": bool(self._tune_task and not self._tune_task.done()),
                     "exploring": self._exploring,
                     "eta_s": (self.tuner.progress or {}).get("eta_s") if self.tuner else None,
                     "queue": self._queue_view(),
                     "status": self.tuner.status if self.tuner else "데모 모드는 기본 전략으로 움직입니다",
                     "pending": self._profile_dirty, "compare": self.last_compare, "doctor": self.doctor_view()},
            "lane": self.lane_info() if self.lane_info is not None else None,
            "trades_today": len(self.pf.trades),
        }
        if not light:
            snap["report"] = build_report(self.db.trades_for_day(self.day.isoformat()), self.risk.capital,
                                          self.day.isoformat())
            snap["trades"] = self.db.trades_for_day(self.day.isoformat())[-50:]
            snap["history"] = {"days": self.db.daily_summary(10), "trades": self.db.recent_trades(20)}
            snap["cumulative"] = self.db.cumulative()
            snap["logs"] = list(self.events.log_history)[-150:]
            snap["settings"] = self.settings_view()
            snap["clock_skew"] = self.clock_skew
            snap["guard"] = self.guard
        return snap
