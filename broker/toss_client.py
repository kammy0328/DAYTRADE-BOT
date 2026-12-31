"""토스증권 Open API 구현체 (REST + WebSocket).

스펙 출처: https://openapi.tossinvest.com/openapi-docs/latest/openapi.json (v1.2.x)
           https://openapi.tossinvest.com/openapi-docs/latest/asyncapi.json

핵심 주의점
- client 당 유효 토큰 1개: 재발급하면 이전 토큰 즉시 무효 → WS 도 재연결 필요
- 계좌/주문/조건주문 API 는 X-Tossinvest-Account 헤더(accountSeq) 필수
- 허용 IP 미등록 시 403 ip-not-allowed (토큰 발급은 access_denied)
- WS: 계정당 연결 2개, 연결당 구독 100건, 선언 5회/초, full-replace 선언, 180초 무송신 시 종료 → 60초마다 텍스트 "PING"
- 주문 정정은 신규 orderId 로 대체(REPLACED)
- clientOrderId 는 10분간 멱등키 → 네트워크 오류 시 같은 키로 재시도해도 중복 주문이 생기지 않음
"""
from __future__ import annotations

import asyncio
import contextvars
import json
import logging
import random
import time
from datetime import datetime
from email.utils import parsedate_to_datetime
from typing import Any, Callable

import aiohttp

from broker.base_client import (BrokerError, ConnState, Holding, MarketDataClient, RankingItem, StockInfo,
                                TradingClient, Warning_)
from broker.rate_limiter import RateLimiter
from core.alert_gate import AlertGate
from core.bar_label import to_raw, to_start
from core.clock import kst_now
from core.live_lock import CODE as LOCK_CODE, MSG as LOCK_MSG, SAVER_PREFIX, live_lock
from core.market import MARKETS, market_of, sec_of
from core.models import BrokerOrderUpdate, OrderType, Side, Tick
from core.ticks import fmt_price
from core.tasks import spawn

log = logging.getLogger("toss")

# 실거래 옆에서 도는 페이퍼 엔진의 조회는 이 값만큼 우선순위를 낮춘다 (실거래 조회·주문이 항상 먼저)
REQ_PRIO = contextvars.ContextVar("toss_req_prio", default=0)


def _f(v, default: float = 0.0) -> float:
    try:
        return float(v) if v is not None else default
    except (TypeError, ValueError):
        return default


def _ts(v: str | None) -> datetime | None:
    if not v:
        return None
    try:
        return datetime.fromisoformat(v)
    except ValueError:
        return None


def parse_order(o: dict, event: str = "") -> BrokerOrderUpdate:
    ex = o.get("execution") or {}
    return BrokerOrderUpdate(
        broker_id=o.get("orderId", ""), symbol=o.get("symbol", ""), side=Side(o.get("side", "BUY")),
        status=o.get("status", ""), quantity=_f(o.get("quantity")), filled_qty=_f(ex.get("filledQuantity")),
        avg_fill_price=_f(ex.get("averageFilledPrice"), 0.0) or None, commission=_f(ex.get("commission")),
        tax=_f(ex.get("tax")), event=event, client_id=o.get("clientOrderId"), price=_f(o.get("price"), 0) or None,
        order_type=o.get("orderType"), ts=_ts(ex.get("filledAt")) or _ts(o.get("orderedAt")),
    )


def parse_investor(res) -> dict[str, dict]:
    out: dict[str, dict] = {}
    for r in (res or {}).get("records") or []:
        d = str(r.get("date", ""))[:10]
        if not d:
            continue
        row = {}
        for k, nm in (("institution", "inst"), ("foreigner", "frgn")):
            x = r.get(k)
            v = x.get("netBuyVolume") if isinstance(x, dict) else None
            if v is not None:
                try:
                    row[nm] = float(v)
                except (TypeError, ValueError):
                    pass
        if row:
            out[d] = row
    return out


class TossClient(MarketDataClient, TradingClient):
    _buy_ids: set[str] = set()

    def __init__(self, settings, is_peak: Callable[[], bool] | None = None,
                 is_market_hours: Callable[[], bool] | None = None, trading_enabled: bool = True):
        self.s = settings
        self.api = settings.api
        self.secrets = settings.secrets
        self.trading_enabled = trading_enabled
        self.limiter = RateLimiter(self.api.rate_limits, self.api.rate_safety, self.api.peak_rate_limits, is_peak)
        self._is_market_hours = is_market_hours or (lambda: True)
        self._session: aiohttp.ClientSession | None = None
        self._token: str | None = None
        self._token_exp = 0.0
        self._token_version = 0
        self._token_lock = asyncio.Lock()
        self.account_seq: str = str(self.secrets.account_seq or "")
        self.clock_skew_s: float | None = None
        self.ip_blocked = False
        self.alert_gate = AlertGate()  # 접속 차단 알림은 한 번만 (Runner 가 파일에 남는 것으로 바꿔 끼움)
        self._auth_fail: BrokerError | None = None      # 토큰 발급이 거절되면 잠깐 쉰다 (30초 → 최대 5분)
        self._auth_wait = 0.0
        self._auth_next = 0.0
        self.auth_error = ""          # 토큰 발급 실패 사유 (키 오류 등), 성공하면 비움
        # websocket
        self.conn = ConnState()
        self._desired: dict[str, list[str]] = {"KR": [], "US": []}   # 시장별 실시간 체결 구독
        self._declare_evt = asyncio.Event()
        self._ws: aiohttp.ClientWebSocketResponse | None = None
        self._ws_task: asyncio.Task | None = None
        self._stop = False
        self._force_reconnect = asyncio.Event()
        self._had_connection = False
        self.on_tick = None
        self.on_orderbook = None
        self.on_order_update = None
        self.on_conditional_update = None
        self.on_reconnected = None
        self.on_alert: Callable[[str, str], None] | None = None
        self._handlers: dict[str, dict] = {}   # 시장별 콜백 (국내·미국 엔진이 클라이언트 하나를 공유)
        self._followers: dict[str, dict] = {}  # 실거래 옆 페이퍼 엔진: 같은 연결로 시세만 받는다 (주문·잔고 이벤트 없음)
        self._owners: dict[str, dict] = {}     # 동전주 탭 실거래: 표시한 종목의 주문 알림 받을 곳
        self.err_counts: dict[str, int] = {}   # API 오류 (코드별, 데이터 품질 기록용. 기록할 때 비운다)
        self.retry_429 = 0                     # 한도 초과로 기다린 횟수
        self._market_hours_fns: list[Callable[[], bool]] = []
        self._hours_by_mk: dict[str, Callable[[], bool]] = {}
        self._stale_streak = 0                 # 받을 게 없어 '끊김'으로 다시 붙은 횟수 (0~4). 체결이 촘촘히 오면 한 단계씩 줄어든다
        self._full_jobs: dict = {}             # 막 끝난 1분봉 조회 (종목, 시각) → 작업. 엔진 여럿이 같이 쓴다
        self._expect_from: float | None = None  # 체결이 와야 하는 상태(열린 시장 + 구독 종목)가 시작된 때 (monotonic)
        self._dense_from = 0.0                 # 체결이 촘촘한지 세는 1분 창의 시작 (monotonic)
        self._dense_n = 0                      # 그 창 안에 온 체결 수
        self.drop_reason = ""                  # 지금 연결이 끝난 까닭 (끝날 때 채운다)
        self.last_drop = ""                    # 바로 앞 연결이 끝난 까닭 (다시 붙었을 때 엔진이 기록에 남긴다)
        self._buy_ids = set()                  # 이 실행에서 낸 매수 주문번호 (실거래 잠금 중 정정을 막는 데 씀)

    def register(self, market: str, *, on_tick=None, on_order_update=None, on_conditional_update=None,
                 on_reconnected=None, on_alert=None, is_market_hours=None) -> None:
        """국내·미국 엔진이 같은 클라이언트(토큰 1개·WS 1개)를 공유할 때 시장별 콜백 등록."""
        self._handlers[market] = {"tick": on_tick, "order": on_order_update, "cond": on_conditional_update,
                                  "reconn": on_reconnected, "alert": on_alert}
        if is_market_hours:
            self._market_hours_fns.append(is_market_hours)
            self._hours_by_mk[market] = is_market_hours
        if on_alert:
            self.on_alert = self._account_alert

    def _account_alert(self, kind: str, msg: str) -> None:
        """접속·계좌 알림은 국내·미국 공통이라 한 번만 보낸다 (예전엔 시장마다 한 통씩 두 통)."""
        for h in self._handlers.values():
            if h.get("alert"):
                h["alert"](kind, msg)
                return

    # ------------------------------------------------------------------ 허용 IP 차단
    def _ip_block(self, src: str, msg: str) -> None:
        """src: 'rest' (토큰·조회·주문) / 'ws' (실시간 시세). 막힌 동안은 처음 한 번 + 하루 한 번만 알린다. 화면 상태는 계속 표시."""
        self.ip_blocked = True
        if src == "ws" and self.alert_gate.is_open("ip:rest"):
            return                                   # 같은 원인: 이미 알림
        if self.on_alert and self.alert_gate.open(f"ip:{src}"):
            self._alert("IP_BLOCKED", msg)

    def _ip_ok(self, src: str) -> None:
        if not self.alert_gate.is_open(f"ip:{src}"):
            return
        told = self.alert_gate.close(f"ip:{src}")
        if not (self.alert_gate.is_open("ip:rest") or self.alert_gate.is_open("ip:ws")):
            self.ip_blocked = False
        if told:
            self._alert("IP_OK", "토스 접속이 다시 됩니다. 시세를 받아 계속합니다." if src == "rest" else
                        "실시간 시세 연결이 다시 됩니다.")

    def retry_auth(self) -> None:
        """쉬는 시간을 없애고 다음 요청에서 바로 토큰을 다시 받아 본다 (허용 IP 를 바꿨을 때, 절전에서 깼을 때)."""
        self._auth_fail, self._auth_wait, self._auth_next = None, 0.0, 0.0

    def _h(self, market: str, key: str, fallback):
        h = self._handlers.get(market)
        return (h or {}).get(key) or fallback

    def _any_market_hours(self) -> bool:
        if not self._market_hours_fns:
            return self._is_market_hours()
        return any(f() for f in self._market_hours_fns)

    def _any_open(self) -> bool:
        """지금 열려 있는 시장이 하나라도 있나 (구독 종목이 있든 없든)."""
        if not self._hours_by_mk:
            return self._any_market_hours()
        for fn in self._hours_by_mk.values():
            try:
                if fn():
                    return True
            except Exception:  # noqa: BLE001
                continue
        return False

    # 12-29 미국장: 본 감시 종목이 비고 거래가 뜸한 동전주 1~2개만 구독된 밤, 실시간 연결이 5시간 반 동안 426번 다시 붙었다.
    # 체결이 하나 오면 바로 원래 기준(8초)으로 돌아갔기 때문: 체결 하나 → 8초 조용 → '끊김' → 다시 붙음 → 체결 하나 → …
    # 이제 체결이 촘촘히 올 때만(1분 안에 DENSE_TICKS 건) 한 단계씩 원래 기준으로 돌아간다. 장이 닫히면 0 으로.
    DENSE_TICKS = 200
    DENSE_WINDOW_S = 60.0
    STALE_MAX = 4                              # 기준은 8초 × 2^0~4 = 8 · 16 · 32 · 64 · 128초

    def _tick_seen(self, now: float | None = None) -> None:
        if not self._stale_streak:
            return
        now = time.monotonic() if now is None else now
        if now - self._dense_from > self.DENSE_WINDOW_S:
            self._dense_from, self._dense_n = now, 0
        self._dense_n += 1
        if self._dense_n >= self.DENSE_TICKS:
            self._stale_streak -= 1
            self._dense_from, self._dense_n = now, 0

    def _stale_now(self, now: float) -> bool:
        """지금 '시세가 끊겼다'고 보고 다시 붙을 것인가 (감시 루프가 1초마다 부른다)."""
        if not self._any_open():
            self._stale_streak = 0             # 장이 닫히면 다음 장은 원래 기준(8초)부터
            self._expect_from = None
            return False
        if not self._ticks_expected():
            self._expect_from = None
            return False
        # 12-28 · 12-29 PC 기록: 09:00:00 에 매번 다시 붙었다 (까닭: 23초 동안 없음). 개장 전에는 조용한 게 정상인데 그 시간까지
        # 세었기 때문 → 체결이 와야 하는 상태가 된 때부터만 센다 (감시 종목이 비었다가 생긴 때도 같다)
        if self._expect_from is None:
            self._expect_from = now
        idle = now - max(self.conn.last_msg_mono, self._expect_from)
        # 12-11: 미국장 중 미국 감시 종목이 비고 국내(닫힌 장) 종목만 구독돼 체결이 안 오자 8초마다 다시 붙기를
        # 1시간 넘게 반복했다 → 열린 시장에 구독 종목이 있을 때만 끊김으로 보고, 다시 붙어도 조용하면 기다리는 시간을 늘린다
        limit = self.api.ws_stale_s * (2 ** min(self._stale_streak, self.STALE_MAX))
        if idle > limit:
            self.conn.last_error = f"stale {idle:.0f}s"
            self.drop_reason = f"체결·응답이 {idle:.0f}초 동안 없음 (기준 {limit:.0f}초)"
            self._stale_streak = min(self._stale_streak + 1, self.STALE_MAX)
            self._dense_from, self._dense_n = now, 0
            return True
        return False

    def _ticks_expected(self) -> bool:
        """지금 열린 시장에 구독 종목이 있나 (체결이 와야 정상인 상태)."""
        if not self._hours_by_mk:
            return bool(self._desired_ticks) and self._any_market_hours()
        for mk, fn in self._hours_by_mk.items():
            try:
                if self._codes(mk) and fn():
                    return True
            except Exception:  # noqa: BLE001
                continue
        return False

    @property
    def _desired_ticks(self) -> list[str]:
        return self._codes("KR") + self._codes("US")

    # ------------------------------------------------------------------ 페이퍼 엔진 (실거래와 따로, 시세만 공유)
    def add_follower(self, key: str, market: str, on_tick=None, on_reconnected=None) -> None:
        self._followers[key] = {"market": market, "tick": on_tick, "reconn": on_reconnected, "list": [], "subs": set()}

    def add_owner(self, owner: str, on_order_update=None, on_conditional_update=None) -> None:
        """같은 계좌의 두 번째 실거래 엔진(동전주 탭): 이 엔진이 표시한 종목의 주문 알림은 여기로 보낸다."""
        self._owners[owner] = {"order": on_order_update, "cond": on_conditional_update}

    def remove_owner(self, owner: str) -> None:
        self._owners.pop(owner, None)

    def _owner_cb(self, market: str, symbol: str, key: str):
        if not self._owners or not symbol:
            return None
        from execution.claims import claims
        h = self._owners.get(claims().owner(market, symbol) or "")
        return (h or {}).get(key)

    def remove_follower(self, key: str) -> None:
        if self._followers.pop(key, None) is not None:
            self._declare_evt.set()

    def set_follower_subs(self, key: str, symbols: list[str]) -> None:
        f = self._followers.get(key)
        if f is None:
            return
        uniq = list(dict.fromkeys(symbols))
        if uniq != f["list"]:
            f["list"], f["subs"] = uniq, set(uniq)
            self._declare_evt.set()

    def _codes(self, market: str) -> list[str]:
        """구독할 종목: 실거래 엔진 것을 먼저 (한도 100개를 넘으면 페이퍼 쪽이 잘린다)."""
        out = list(self._desired.get(market, []))
        seen = set(out)
        for f in self._followers.values():
            if f["market"] == market:
                for c in f["list"]:
                    if c not in seen:
                        seen.add(c)
                        out.append(c)
        return out

    @property
    def is_live(self) -> bool:
        return self.trading_enabled

    # ------------------------------------------------------------------ lifecycle
    async def start(self) -> None:
        if self._session is None:
            timeout = aiohttp.ClientTimeout(total=self.api.http_timeout_s)
            self._session = aiohttp.ClientSession(timeout=timeout)
        try:
            await self.ensure_token()
        except BrokerError as e:
            if e.code != "missing-credentials" and self._ws_task is None:
                # 켤 때 막혀 있어도(허용 IP 등) 실시간 연결은 계속 시도한다: 풀리면 다시 켜지 않아도 시세가 이어지게
                self._start_ws()
            raise
        if not self.account_seq:
            # 페이퍼(시세 전용)에서도 계좌 조회(주문가능금액·수수료율)는 하므로 계좌 번호를 미리 찾는다
            try:
                await self._resolve_account()
            except BrokerError as e:
                if self.trading_enabled:
                    raise
                log.warning("계좌 확인 실패(%s): 페이퍼는 계속 진행", e.code)
        if self._ws_task is None:
            self._start_ws()

    def _start_ws(self) -> None:
        if not self.conn.connected and not self.conn.down_since_mono:
            self.conn.down_since_mono = time.monotonic()        # 처음 붙기 전부터 잰다 (계속 못 붙으면 1분 뒤 경고)
        self._ws_task = asyncio.create_task(self._ws_loop(), name="toss-ws")

    async def close(self) -> None:
        self._stop = True
        self._declare_evt.set()
        self._force_reconnect.set()
        if self._ws is not None:
            await self._ws.close()
        if self._ws_task:
            self._ws_task.cancel()
            try:
                await self._ws_task
            except (asyncio.CancelledError, Exception):
                pass
        if self._session:
            await self._session.close()
            self._session = None

    # ------------------------------------------------------------------ auth
    async def ensure_token(self, force: bool = False, min_left: float | None = None,
                           rejected: str | None = None) -> str:
        """min_left: 남은 시간이 이 초보다 짧을 때만 새로 받는다 (장 시작 전 미리 갱신용). 잠금을 얻은 뒤 다시 보므로 엔진 여럿이
        같은 순간에 불러도 한 번만 발급한다. 12-28 23:10: 엔진 셋이 각자 '8시간 안 남음'을 본 뒤 차례로 강제 발급해 2초에 세 번 바뀌었고,
        먼저 받은 토큰으로 나가던 장 운영 정보 조회가 token-revoked 로 실패했다."""
        async with self._token_lock:
            # rejected: 401 을 받은 요청이 썼던 토큰. 그새 다른 요청이 이미 새로 받았으면 그 토큰으로 다시 보내면 된다.
            # 2027-01-01 06:17: 만료 1시간 전 갱신 직후, 옛 토큰으로 나가 있던 일봉 요청들이 모두 token-revoked 를 받고 저마다
            # 강제 발급 → 새 토큰이 앞 토큰을 또 무효로 만들어 3분 동안 200번 발급 (일봉 262종목 실패, WebSocket 재연결 198번).
            if force and rejected is not None and self._token and rejected != self._token:
                return self._token
            if min_left is not None and self._token and self._token_exp - time.time() >= min_left:
                return self._token
            if min_left is None and not force and self._token \
                    and time.time() < self._token_exp - self.api.token_refresh_margin_s:
                return self._token
            if not self.secrets.client_id or not self.secrets.client_secret:
                raise BrokerError(0, "missing-credentials", ".env 에 TOSS_CLIENT_ID / TOSS_CLIENT_SECRET 을 설정하세요")
            if self._auth_fail is not None and time.monotonic() < self._auth_next:
                f = self._auth_fail                  # 거절된 지 얼마 안 됨: 토스에 다시 묻지 않고 같은 이유로 실패
                raise BrokerError(f.status, f.code, f.message)
            await self.limiter.acquire("AUTH", 0)
            assert self._session is not None
            async with self._session.post(
                    f"{self.api.rest_base}/oauth2/token",
                    data={"grant_type": "client_credentials", "client_id": self.secrets.client_id,
                          "client_secret": self.secrets.client_secret},
                    headers={"Content-Type": "application/x-www-form-urlencoded"}) as r:
                body = await r.json(content_type=None)
                if r.status != 200:
                    code = body.get("error") if isinstance(body.get("error"), str) else \
                        (body.get("error") or {}).get("code", "auth-failed")
                    if r.status == 403 or code == "access_denied":
                        self._ip_block("rest", "토스가 이 PC 의 접속을 막았습니다 (허용 IP 아님). 시세를 못 받아 가상 매매 기록도 멈춥니다. "
                                               "토스증권 WTS > 설정 > Open API > 허용 IP 에 지금 공인 IP 를 넣어 주세요. 풀리면 알려 드립니다.")
                    self.auth_error = str(code)
                    err = BrokerError(r.status, str(code), str(body))
                    if 400 <= r.status < 500 and r.status != 429:
                        self._auth_wait = min(300.0, self._auth_wait * 2 or 30.0)
                        self._auth_fail, self._auth_next = err, time.monotonic() + self._auth_wait
                    raise err
            self.auth_error = ""
            self.retry_auth()
            self._token = body["access_token"]
            self._token_exp = time.time() + float(body.get("expires_in", 86400))
            self._token_version += 1
            if not self.alert_gate.is_open("ip:rest"):       # 막혔던 동안은 실제 조회가 되는 것까지 보고 푼다 (_ip_ok)
                self.ip_blocked = False
            log.info("토큰 발급 완료 (v%d, 만료 %ds)", self._token_version, int(body.get("expires_in", 0)))
            return self._token

    def token_expires_in(self) -> float:
        return max(0.0, self._token_exp - time.time())

    async def _resolve_account(self) -> None:
        res = await self._request("GET", "/api/v1/accounts", "ACCOUNT")
        accts = [a for a in res if a.get("accountType") == "BROKERAGE"]
        if not accts:
            raise BrokerError(404, "account-not-found", "종합매매 계좌가 없습니다")
        self.account_seq = str(accts[0]["accountSeq"])
        self._declare_evt.set()                      # 계좌를 늦게 찾았으면 주문 알림 구독을 다시 선언

    def _alert(self, kind: str, msg: str) -> None:
        if self.on_alert:
            try:
                self.on_alert(kind, msg)
            except Exception:  # pragma: no cover
                pass

    # ------------------------------------------------------------------ REST core
    async def _request(self, method: str, path: str, group: str, *, params: dict | None = None,
                       body: dict | None = None, account: bool = False, priority: int = 5,
                       retries: int = 3, idempotent: bool | None = None) -> Any:
        if idempotent is None:
            idempotent = method == "GET"
        attempt = 0
        refreshed = False
        while True:
            attempt += 1
            token = await self.ensure_token()
            await self.limiter.acquire(group, priority + REQ_PRIO.get())
            headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
            if account:
                if not self.account_seq:
                    await self._resolve_account()
                headers["X-Tossinvest-Account"] = self.account_seq
            if body is not None:
                headers["Content-Type"] = "application/json"
            if self._session is None:
                # 12-09 04:03: 페이퍼 운용 금액을 바꿔 엔진을 다시 켤 때 닫힌 클라이언트로 남은 준비 작업이 assert 로 죽어
                # 'Task exception was never retrieved' 가 쏟아짐 → 호출하는 쪽이 이미 처리하는 BrokerError 로
                raise BrokerError(0, "CLIENT_CLOSED", "연결을 닫는 중입니다")
            self._guard_buy(method, path, body)      # 보내기 직전 (한도 대기·재시도 사이에 잠갔어도 안 나가게)
            try:
                async with self._session.request(method, f"{self.api.rest_base}{path}", params=params,
                                                 json=body, headers=headers) as r:
                    self.limiter.observe_headers(group, r.headers)
                    self._observe_date(r.headers)
                    data = await r.json(content_type=None) if r.content_length != 0 else {}
                    if 200 <= r.status < 300:
                        self._ip_ok("rest")
                        return (data or {}).get("result", data)
                    err = (data or {}).get("error") or {}
                    code = err.get("code", "unknown") if isinstance(err, dict) else str(err)
                    msg = err.get("message", "") if isinstance(err, dict) else ""
                    if r.status == 429 and attempt <= retries:
                        self.retry_429 += 1
                        ra = _f(r.headers.get("Retry-After"), 1.0)
                        self.limiter.penalize(group, ra)
                        await asyncio.sleep(ra * (2 ** (attempt - 1)) + random.random() * 0.2)
                        continue
                    if r.status == 401 and code in ("expired-token", "invalid-token", "token-revoked") and not refreshed:
                        refreshed = True
                        await self.ensure_token(force=True, rejected=token)
                        continue
                    if r.status == 403 and code == "ip-not-allowed":
                        self._ip_block("rest", "토스가 이 PC 의 접속을 막았습니다 (허용 IP 아님). 공인 IP 가 바뀌었는지 확인하고 토스증권 WTS > "
                                               "설정 > Open API > 허용 IP 에 지금 공인 IP 를 넣어 주세요. 풀리면 알려 드립니다.")
                    if r.status >= 500 and idempotent and attempt <= retries:
                        await asyncio.sleep(0.5 * 2 ** (attempt - 1))
                        continue
                    k = f"{r.status} {code}"
                    self.err_counts[k] = self.err_counts.get(k, 0) + 1
                    raise BrokerError(r.status, code, msg, err.get("data") if isinstance(err, dict) else None)
            except (aiohttp.ClientError, asyncio.TimeoutError) as e:
                if idempotent and attempt <= retries:
                    await asyncio.sleep(0.4 * 2 ** (attempt - 1))
                    continue
                self.err_counts["network"] = self.err_counts.get("network", 0) + 1
                raise BrokerError(0, "network", repr(e)) from e

    def _observe_date(self, headers) -> None:
        d = headers.get("Date")
        if not d:
            return
        try:
            server = parsedate_to_datetime(d).timestamp()
            self.clock_skew_s = time.time() - server  # +면 로컬이 빠름 (해상도 1초)
        except (TypeError, ValueError):
            pass

    # ------------------------------------------------------------------ market data
    async def get_candles_1m(self, symbol: str, count: int = 200, before: datetime | None = None) -> list[dict]:
        """1분봉. t 는 봉이 '시작한' 시각 (토스가 주는 끝 시각을 바꿈: core/bar_label.py). before 도 시작 시각이고 그 봉까지 포함한다."""
        params = {"symbol": symbol, "interval": "1m", "count": min(200, count)}
        if before:
            params["before"] = to_raw(before).isoformat()
        res = await self._request("GET", "/api/v1/candles", "MARKET_DATA_CHART", params=params)
        return _minute(_candles(res, MARKETS[market_of(symbol)].tz))

    async def full_bars(self, symbol: str, start: datetime, count: int = 10) -> list[dict]:
        """start 에 시작해 방금 끝난 1분봉까지의 분봉 (전체 거래량). 여러 엔진이 같은 순간 물어도 토스에는 한 번만 묻는다.
        막 끝난 봉이 아직 안 올라왔으면 잠깐 뒤 다시 본다 (두 번까지). 그래도 없으면 있는 것만 돌려준다."""
        key = (symbol, start, max(10, count))
        t = self._full_jobs.get(key)
        if t is None:
            async def job():
                rows: list[dict] = []
                for wait in (0.0, 0.5, 0.9):
                    if wait:
                        await asyncio.sleep(wait)
                    rows = await self.get_candles_1m(symbol, key[2])
                    if any(r["t"] == start for r in rows):
                        break
                return rows
            for k in [k for k, v in self._full_jobs.items() if v.done()][:-50]:
                self._full_jobs.pop(k, None)
            t = self._full_jobs[key] = asyncio.ensure_future(job())
            t.add_done_callback(lambda f: f.cancelled() or f.exception())     # 기다리던 쪽이 먼저 포기했어도 오류를 거둬 둔다
        return await asyncio.shield(t)

    async def get_daily_candles(self, symbol: str, count: int = 2) -> list[dict]:
        res = await self._request("GET", "/api/v1/candles", "MARKET_DATA_CHART",
                                  params={"symbol": symbol, "interval": "1d", "count": max(1, min(200, count))})   # 최대 200
        return _candles(res, MARKETS[market_of(symbol)].tz)

    async def get_flow(self, symbol: str) -> dict | None:
        """오늘 수급 (국내만): 외국인·기관 순매수(장중 잠정, 개인은 장중 제공 안 됨)와 프로그램 순매수(장중 계속 갱신). 단위: 주."""
        def _net(x):
            v = (x or {}).get("netBuyVolume") if isinstance(x, dict) else None
            return None if v is None else _f(v)
        try:
            inv, prog = await asyncio.gather(
                self._request("GET", f"/api/v1/stocks/{symbol}/investor-trading", "STOCK_TRADING_TREND", params={"count": 1}),
                self._request("GET", f"/api/v1/stocks/{symbol}/program-trades", "STOCK_TRADING_TREND", params={"count": 1}))
        except BrokerError:
            return None
        today = datetime.now(MARKETS["KR"].tz).date().isoformat()
        out: dict = {"symbol": symbol}
        r = ((inv or {}).get("records") or [None])[0]
        if r and str(r.get("date", ""))[:10] == today:
            f, i = _net(r.get("foreigner")), _net(r.get("institution"))
            out.update(foreigner=f, institution=i, at=r.get("updatedAt"))
        p = ((prog or {}).get("records") or [None])[0]
        if p and str(p.get("date", ""))[:10] == today:
            a, n = _net(p.get("arbitrage")), _net(p.get("nonArbitrage"))
            if a is not None or n is not None:
                out["program"] = (a or 0.0) + (n or 0.0)
        return out if len(out) > 1 else None

    async def get_investor_history(self, symbol: str, count: int = 30) -> dict[str, dict]:
        """국내 종목의 날짜별 투자자 순매수 (주). {날짜: {"inst": 기관, "frgn": 외국인}}. 오늘 값은 장중 잠정."""
        res = await self._request("GET", f"/api/v1/stocks/{symbol}/investor-trading", "STOCK_TRADING_TREND",
                                  params={"count": max(1, min(100, count))})
        return parse_investor(res)

    def tick_volume_partial(self, market: str) -> bool:
        # 12-29: 12-24·12-28 미국 일지에서 실시간 체결로 잡힌 거래량은 순위의 하루 누적 거래량 증가분의 6~37% 뿐이었다
        # (국내는 해당 없음). 그래서 미국 RVOL 이 장 내내 낮게 나와 신호가 'RVOL 부족'으로 막혔다.
        return market == "US"

    async def get_rankings(self, kind: str = "MARKET_TRADING_AMOUNT", count: int = 100,
                           exclude_caution: bool = True, market: str = "KR") -> list[RankingItem]:
        res = await self._request("GET", "/api/v1/rankings", "RANKING", params={
            "type": kind, "marketCountry": market,
            # 상승률 순위는 realtime 을 지원하지 않음 → 당일(1d)
            "duration": "1d" if kind in ("TOP_GAINERS", "TOP_LOSERS") else "realtime",
            "excludeInvestmentCaution": "true" if exclude_caution else "false", "count": count})
        out = []
        for it in (res or {}).get("rankings", []):
            p = it.get("price") or {}
            last, vol, amt = _f(p.get("lastPrice")), _f(it.get("tradingVolume")), _f(it.get("tradingAmount"))
            if market == "US" and last and vol:
                # 12-09: 토스 순위의 미국 거래대금은 원화로 온다 (TROO $1.66 에 37억). 리플레이(가격×거래량, 달러)와
                # 같은 기준이 되게 달러로 바꾼다 (설정의 미국 거래대금 기준도 달러)
                amt = last * vol
            out.append(RankingItem(rank=int(it.get("rank", 0)), symbol=it["symbol"], last_price=last,
                                   base_price=_f(p.get("basePrice")), change_rate=_f(p.get("changeRate")),
                                   volume=vol, amount=amt))
        return out

    async def get_stocks(self, symbols: list[str]) -> dict[str, StockInfo]:
        out: dict[str, StockInfo] = {}
        for i in range(0, len(symbols), 200):
            chunk = symbols[i:i + 200]
            res = await self._request("GET", "/api/v1/stocks", "STOCK", params={"symbols": ",".join(chunk)})
            for s in res or []:
                kd = s.get("koreanMarketDetail") or {}
                out[s["symbol"]] = StockInfo(
                    symbol=s["symbol"], name=s.get("name", s["symbol"]), market=s.get("market", ""),
                    security_type=s.get("securityType", "STOCK"), is_common=bool(s.get("isCommonShare", True)),
                    status=s.get("status", "ACTIVE"), suspended=bool(kd.get("krxTradingSuspended")),
                    liquidation=bool(kd.get("liquidationTrading")), en_name=s.get("englishName") or "")
        return out

    async def get_warnings(self, symbol: str) -> list[Warning_]:
        res = await self._request("GET", f"/api/v1/stocks/{symbol}/warnings", "STOCK")
        return [Warning_(w.get("warningType", ""), w.get("startDate"), w.get("endDate")) for w in res or []]

    async def get_price_limits(self, symbol: str):
        res = await self._request("GET", "/api/v1/price-limits", "MARKET_DATA", params={"symbol": symbol})
        return _f(res.get("upperLimitPrice"), 0) or None, _f(res.get("lowerLimitPrice"), 0) or None

    async def get_orderbook(self, symbol: str) -> dict | None:
        """최우선 매도·매수 호가. {"ask", "bid", "ask_vol", "bid_vol"}"""
        res = await self._request("GET", "/api/v1/orderbook", "MARKET_DATA", params={"symbol": symbol})
        asks, bids = (res or {}).get("asks") or [], (res or {}).get("bids") or []
        if not asks or not bids:
            return None
        a = min(asks, key=lambda x: _f(x.get("price")) or 1e18)
        b = max(bids, key=lambda x: _f(x.get("price")))
        return {"ask": _f(a.get("price")), "bid": _f(b.get("price")),
                "ask_vol": _f(a.get("volume")), "bid_vol": _f(b.get("volume"))}

    async def get_index_prices(self, symbols: list[str]) -> dict[str, float]:
        res = await self._request("GET", "/api/v1/market-indicators/prices", "MARKET_INDICATOR",
                                  params={"symbols": ",".join(symbols)})
        return {r["symbol"]: _f(r.get("lastPrice")) for r in res or []}

    async def get_index_candles_1m(self, symbol: str, count: int = 200) -> list[dict]:
        res = await self._request("GET", f"/api/v1/market-indicators/{symbol}/candles", "MARKET_INDICATOR_CHART",
                                  params={"interval": "1m", "count": count})
        return _minute(_candles(res))

    async def get_index_daily(self, symbol: str, count: int = 3) -> list[dict]:
        res = await self._request("GET", f"/api/v1/market-indicators/{symbol}/candles", "MARKET_INDICATOR_CHART",
                                  params={"interval": "1d", "count": count})
        return _candles(res)

    async def get_index_prev_close(self, symbol: str) -> float | None:
        res = await self._request("GET", f"/api/v1/market-indicators/{symbol}/candles", "MARKET_INDICATOR_CHART",
                                  params={"interval": "1d", "count": 3})
        cs = _candles(res)
        today = kst_now().date()
        prev = [c for c in cs if c["t"].date() < today]
        return prev[-1]["c"] if prev else None

    async def get_market_calendar(self, market: str = "KR") -> dict | None:
        res = await self._request("GET", f"/api/v1/market-calendar/{market}", "MARKET_INFO")
        today = (res or {}).get("today") or {}
        if market == "KR":
            integ = today.get("integrated")
            return (integ or {}).get("regularMarket") if integ else None
        return today.get("regularMarket")

    # ------------------------------------------------------------------ trading
    def _need_trading(self) -> None:
        if not self.trading_enabled:
            raise BrokerError(0, "trading-disabled", "이 클라이언트는 시세 전용입니다")

    def _guard_buy(self, method: str, path: str, body: dict | None) -> None:
        """실거래 잠금: 실제 매수가 되는 요청은 여기서 막는다 (어느 기능이 냈든). 매도·취소·조회·매도 조건주문은 그대로."""
        if method in ("GET", "DELETE") or not live_lock().on:
            return
        if path == "/api/v1/orders" and str((body or {}).get("clientOrderId") or "").startswith(SAVER_PREFIX):
            return                                       # 장기 모으기는 잠금 예외 (12-23 사용자 요청)
        parts = [body or {}] + [v for v in (body or {}).values() if isinstance(v, dict)]
        buy = any(str(p.get(k) or "").upper() == "BUY" for p in parts for k in ("side", "orderSide"))
        if path.endswith("/modify"):
            buy = buy or path.split("/")[-2] in self._buy_ids
        if buy:
            raise BrokerError(423, LOCK_CODE, LOCK_MSG)

    async def place_order(self, client_id, symbol, side, qty, order_type, price) -> str:
        self._need_trading()
        body = {"clientOrderId": client_id, "symbol": symbol, "side": side.value,
                "orderType": order_type.value, "quantity": str(int(qty)), "timeInForce": "DAY"}
        if order_type == OrderType.LIMIT:
            body["price"] = fmt_price(price, sec_of(symbol))
        # clientOrderId 멱등키 덕분에 네트워크 오류 재시도가 안전하다
        self._guard_buy("POST", "/api/v1/orders", body)
        res = await self._request("POST", "/api/v1/orders", "ORDER", body=body, account=True, priority=0,
                                  idempotent=True)
        if side == Side.BUY:
            self._buy_ids.add(str(res["orderId"]))
        return res["orderId"]

    async def modify_order(self, broker_id, qty, order_type, price, symbol: str | None = None) -> str:
        self._need_trading()
        us = bool(symbol) and market_of(symbol) == "US"
        if us and order_type != OrderType.LIMIT:
            # 미국 주식 정정은 가격만 바꿀 수 있다 → 시장가 전환은 취소 후 새 주문으로 (order_manager 가 처리)
            raise BrokerError(400, "modify-restricted", "미국 주식은 시장가로 정정할 수 없음")
        body = {"orderType": order_type.value}
        if not us:
            body["quantity"] = str(int(qty))   # 미국은 수량을 보내면 400 us-modify-quantity-not-supported
        if order_type == OrderType.LIMIT:
            body["price"] = fmt_price(price, sec_of(symbol)) if symbol else \
                fmt_price(price, "US_STOCK" if isinstance(price, float) and price % 1 else "STOCK")
        res = await self._request("POST", f"/api/v1/orders/{broker_id}/modify", "ORDER", body=body,
                                  account=True, priority=0, idempotent=False)
        if str(broker_id) in self._buy_ids:
            self._buy_ids.add(str(res["orderId"]))
        return res["orderId"]

    async def cancel_order(self, broker_id) -> None:
        self._need_trading()
        await self._request("POST", f"/api/v1/orders/{broker_id}/cancel", "ORDER", body={}, account=True,
                            priority=0, idempotent=False)

    async def get_order(self, broker_id) -> BrokerOrderUpdate:
        res = await self._request("GET", f"/api/v1/orders/{broker_id}", "ORDER_HISTORY", account=True, priority=1)
        return parse_order(res)

    async def get_open_orders(self) -> list[BrokerOrderUpdate]:
        res = await self._request("GET", "/api/v1/orders", "ORDER_HISTORY", params={"status": "OPEN"},
                                  account=True, priority=2)
        return [parse_order(o) for o in (res or {}).get("orders", [])]

    async def get_holdings(self, market: str = "KR") -> list[Holding]:
        res = await self._request("GET", "/api/v1/holdings", "ASSET", account=True, priority=2)
        out = []
        for it in (res or {}).get("items", []):
            if it.get("marketCountry") != market:
                continue
            out.append(Holding(symbol=it["symbol"], name=it.get("name", ""), qty=int(_f(it.get("quantity"))),
                               avg_price=_f(it.get("averagePurchasePrice")), last_price=_f(it.get("lastPrice"))))
        return out

    async def get_buying_power(self, market: str = "KR") -> float:
        res = await self._request("GET", "/api/v1/buying-power", "ORDER_INFO",
                                  params={"currency": MARKETS[market].currency}, account=True, priority=3)
        return _f(res.get("cashBuyingPower"))

    async def get_exchange_rate(self, base: str = "USD", quote: str = "KRW") -> float | None:
        res = await self._request("GET", "/api/v1/exchange-rate", "MARKET_INFO",
                                  params={"baseCurrency": base, "quoteCurrency": quote})
        return _f((res or {}).get("rate")) or None

    def status(self) -> dict:
        """토스 연결 상태 (화면 표시용)."""
        if not (self.secrets.client_id and self.secrets.client_secret):
            return {"state": "nokey", "label": "토스 키 없음"}
        if self.ip_blocked:
            return {"state": "ip", "label": "토스 차단: 허용 IP 아님"}
        if self.auth_error:
            return {"state": "auth", "label": f"토스 인증 실패 ({self.auth_error})"}
        if not self._token:
            return {"state": "connecting", "label": "토스 연결 중"}
        if not self.conn.connected:
            # 12-11: 잠깐 다시 붙는 동안에도 빨간 '실시간 연결 대기'가 떠 끊긴 것처럼 보였다 → 1분 안은 회색 '다시 연결 중',
            # 1분 넘게 끊겨 있을 때만 경고 (몇 분째인지 함께)
            since = self.conn.down_since_mono or 0.0
            down = time.monotonic() - since if since else 0.0
            if down < 60:
                return {"state": "reconn", "label": "토스 연결됨 · 실시간 시세 다시 연결 중"}
            return {"state": "ws", "label": f"토스 로그인됨 · 실시간 시세 끊김 {int(down // 60)}분째"}
        return {"state": "ok", "label": "토스 연결됨"}

    async def get_commission_rate(self, market: str = "KR") -> float | None:
        res = await self._request("GET", "/api/v1/commissions", "ORDER_INFO", account=True, priority=6)
        for r in res or []:
            if r.get("marketCountry") == market:
                return _f(r.get("commissionRate"))
        return None

    async def place_stop_conditional(self, client_id, symbol, qty, trigger, expire_date) -> str:
        self._need_trading()
        body = {"symbol": symbol, "type": "SINGLE", "quantity": str(int(qty)), "orderType": "MARKET",
                "clientOrderId": client_id, "expireDate": expire_date,
                "first": {"orderSide": "SELL", "triggerPrice": fmt_price(trigger, sec_of(symbol))}}
        res = await self._request("POST", "/api/v1/conditional-orders", "CONDITIONAL_ORDER", body=body,
                                  account=True, priority=1, idempotent=True)
        return res["conditionalOrderId"]

    async def cancel_conditional(self, cond_id) -> None:
        self._need_trading()
        await self._request("DELETE", f"/api/v1/conditional-orders/{cond_id}", "CONDITIONAL_ORDER",
                            account=True, priority=0, idempotent=False)

    async def list_open_conditionals(self) -> list[dict]:
        res = await self._request("GET", "/api/v1/conditional-orders", "CONDITIONAL_ORDER_HISTORY",
                                  params={"status": "OPEN", "limit": 100}, account=True, priority=3)
        return (res or {}).get("conditionalOrders", [])

    # ------------------------------------------------------------------ websocket
    async def set_tick_subscriptions(self, symbols: list[str], market: str = "KR") -> None:
        uniq = list(dict.fromkeys(symbols))
        if uniq != self._desired.get(market):
            self._desired[market] = uniq
            self._declare_evt.set()

    def force_reconnect(self, reason: str = "") -> None:
        self.retry_auth()
        self.conn.last_error = reason or "forced"
        self._force_reconnect.set()

    def _declaration(self) -> list:
        decl: list = [{"id": f"req-{int(time.time()*1000)}"}]
        budget = 100
        acct = []
        if self.trading_enabled and self.account_seq:
            acct = [self.account_seq]
            budget -= 2
        # 한도(100)는 국내·미국 합계: 지금 열려 있는 쪽을 먼저 채운다 (동전주 탭까지 켜지면 닫힌 시장 감시 종목이 자리를 먹지 않게)
        from datetime import datetime as _dt
        from core.market import MARKETS
        now = _dt.now(MARKETS["KR"].tz)
        kr_first = now.weekday() < 5 and 7 <= now.hour < 17
        if kr_first:
            kr = self._codes("KR")[:budget]
            us = self._codes("US")[:max(0, budget - len(kr))]
        else:
            us = self._codes("US")[:budget]
            kr = self._codes("KR")[:max(0, budget - len(us))]
        if kr:
            decl.append({"type": "trade:kr", "codes": kr})
        if us:
            decl.append({"type": "trade:us", "codes": us})
        if acct:
            decl.append({"type": "personal:order", "codes": acct})
            decl.append({"type": "personal:conditional-order", "codes": acct})
        return decl

    async def _ws_loop(self) -> None:
        backoff = 1.0
        while not self._stop:
            token_v = self._token_version
            try:
                token = await self.ensure_token()
                assert self._session is not None
                self._ws = await self._session.ws_connect(
                    self.api.ws_url, headers={"Authorization": f"Bearer {token}"}, heartbeat=None,
                    timeout=aiohttp.ClientWSTimeout(ws_close=5.0), max_msg_size=4 * 1024 * 1024)
            except aiohttp.WSServerHandshakeError as e:
                self.conn.connected = False
                self.conn.last_error = f"handshake {e.status}"
                if not self.conn.down_since_mono:
                    self.conn.down_since_mono = time.monotonic()
                if e.status == 401:
                    await self._safe_refresh()
                elif e.status == 403:
                    self._ip_block("ws", "토스 실시간 시세 연결이 거부됐습니다 (허용 IP). 토스증권 WTS > 설정 > Open API > 허용 IP 를 확인하세요.")
                    backoff = 30.0
                await self._sleep_backoff(backoff)
                backoff = min(backoff * 2, 30.0)
                continue
            except Exception as e:  # 네트워크
                self.conn.connected = False
                self.conn.last_error = repr(e)
                if not self.conn.down_since_mono:
                    self.conn.down_since_mono = time.monotonic()
                await self._sleep_backoff(backoff)
                backoff = min(backoff * 2, 30.0)
                continue

            backoff = 1.0
            self._ip_ok("ws")
            self.conn.connected = True
            self.conn.last_msg_mono = time.monotonic()
            self.conn.down_since_mono = 0.0
            first = not self._had_connection
            if not first:
                self.conn.reconnects += 1
            self._had_connection = True
            self._force_reconnect.clear()
            self._declare_evt.set()
            self.last_drop, self.drop_reason = self.drop_reason, ""
            tasks = [asyncio.create_task(self._ws_pinger()), asyncio.create_task(self._ws_declarer()),
                     asyncio.create_task(self._ws_reader()), asyncio.create_task(self._ws_watchdog(token_v))]
            if not first:
                cbs = [h["reconn"] for h in self._handlers.values() if h.get("reconn")] or \
                    ([self.on_reconnected] if self.on_reconnected else [])
                cbs += [f["reconn"] for f in self._followers.values() if f.get("reconn")]
                for cb in cbs:
                    spawn(cb())
            done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for t in pending:
                t.cancel()
            if not self.drop_reason:
                self.drop_reason = "연결이 끊김"
            try:
                await self._ws.close()
            except Exception:
                pass
            self.conn.connected = False
            self.conn.down_since_mono = time.monotonic()
            await asyncio.sleep(0.3)

    async def _sleep_backoff(self, s: float) -> None:
        try:
            await asyncio.wait_for(self._force_reconnect.wait(), timeout=s + random.random() * 0.5)
        except asyncio.TimeoutError:
            pass
        self._force_reconnect.clear()

    async def _safe_refresh(self) -> None:
        try:
            await self.ensure_token(force=True)
        except BrokerError as e:
            self.conn.last_error = str(e)

    async def _ws_pinger(self) -> None:
        while True:
            await asyncio.sleep(self.api.ws_ping_interval_s)
            await self._ws.send_str("PING")

    async def _ws_declarer(self) -> None:
        last = 0.0
        while True:
            await self._declare_evt.wait()
            self._declare_evt.clear()
            gap = time.monotonic() - last
            if gap < 0.25:  # 5회/초 제한 여유
                await asyncio.sleep(0.25 - gap)
            await self._ws.send_str(json.dumps(self._declaration()))
            last = time.monotonic()

    async def _ws_watchdog(self, token_v: int) -> None:
        while True:
            await asyncio.sleep(1.0)
            if self._force_reconnect.is_set():
                self.drop_reason = "다시 연결 요청"
                return
            if self._token_version != token_v:
                self.drop_reason = "접근 토큰이 바뀜"
                return  # 토큰이 바뀌면 이전 연결은 곧 auth-revoked → 선제 재연결
            if self._stale_now(time.monotonic()):
                return

    async def _ws_reader(self) -> None:
        async for msg in self._ws:
            if msg.type != aiohttp.WSMsgType.TEXT:
                if msg.type in (aiohttp.WSMsgType.CLOSED, aiohttp.WSMsgType.ERROR):
                    self.drop_reason = "서버가 연결을 닫음"
                    return
                continue
            self.conn.last_msg_mono = time.monotonic()
            try:
                frame = json.loads(msg.data)
            except ValueError:
                continue
            self.handle_frame(frame)
            if frame.get("type") == "error":
                code = (frame.get("error") or {}).get("code")
                if code in ("auth-revoked", "server-shutdown"):
                    self.drop_reason = f"서버 알림 {code}"
                    if code == "auth-revoked":
                        await self._safe_refresh()
                    return

    def handle_frame(self, frame: dict) -> None:
        """수신 프레임 디스패치 (테스트에서 직접 호출 가능)."""
        ftype = frame.get("type")
        if ftype == "message":
            topic: str = frame.get("topic", "")
            data = frame.get("data") or {}
            if topic.startswith("trade:kr:") or topic.startswith("trade:us:"):
                mk = "KR" if topic.startswith("trade:kr:") else "US"
                self._tick_seen()
                cb = self._h(mk, "tick", self.on_tick)
                sym = topic[9:]
                fol = [f["tick"] for f in self._followers.values()
                       if f["market"] == mk and f.get("tick") and sym in f["subs"]]
                if cb or fol:
                    ts = (_ts(data.get("timestamp")) or kst_now()).astimezone(MARKETS[mk].tz)
                    t = Tick(sym, _f(data.get("price")), _f(data.get("volume")), ts)
                    if cb and sym in self._desired.get(mk, ()):
                        cb(t)
                    elif cb and not fol:
                        cb(t)              # 예전처럼: 페이퍼가 없으면 구독 목록 밖 체결도 넘긴다
                    for f in fol:          # 페이퍼 엔진 오류가 실거래 처리를 막지 않게
                        try:
                            f(t)
                        except Exception:  # noqa: BLE001
                            log.exception("페이퍼 엔진 체결 처리 오류")
            elif topic.startswith("orderbook:"):
                if self.on_orderbook:
                    self.on_orderbook(topic.split(":", 2)[2], data)
            elif topic.startswith("personal:order:"):
                if data.get("order"):
                    u = parse_order(data["order"], data.get("event", ""))
                    cb = self._owner_cb(market_of(u.symbol), u.symbol, "order") \
                        or self._h(market_of(u.symbol), "order", self.on_order_update)
                    if cb:
                        cb(u)
            elif topic.startswith("personal:conditional-order:"):
                sym = (data.get("conditionalOrder") or {}).get("symbol", "")
                cb = self._owner_cb(market_of(sym), sym, "cond") if sym else None
                cb = cb or self._h(market_of(sym) if sym else "KR", "cond", self.on_conditional_update)
                if cb:
                    cb(data)
        elif ftype == "subscriptions":
            self.conn.subscribed = frame.get("subscribed", [])
            rej = frame.get("rejected", [])
            self.conn.rejected = rej
            bad = {r.get("target", "").split(":")[-1] for r in rej
                   if r.get("code") in ("stock-not-found", "symbol-market-mismatch")}
            if bad:
                for mk in self._desired:
                    self._desired[mk] = [s for s in self._desired[mk] if s not in bad]
                for f in self._followers.values():
                    f["list"] = [s for s in f["list"] if s not in bad]
                    f["subs"] = set(f["list"])
        elif ftype == "error":
            code = (frame.get("error") or {}).get("code")
            self.conn.last_error = code or "error"
            if code == "rate-limit-exceeded":
                loop = asyncio.get_event_loop()
                loop.call_later(1.1, self._declare_evt.set)


def _minute(cs: list[dict]) -> list[dict]:
    """1분봉의 시각을 끝 → 시작으로."""
    for c in cs:
        c["t"] = to_start(c["t"])
    return cs


def _candles(res, tz=None) -> list[dict]:
    cs = []
    for c in (res or {}).get("candles", []):
        t = _ts(c.get("timestamp"))
        if t is None:
            continue
        if tz is not None:
            t = t.astimezone(tz)
        cs.append({"t": t, "o": _f(c.get("openPrice")), "h": _f(c.get("highPrice")), "l": _f(c.get("lowPrice")),
                   "c": _f(c.get("closePrice")), "v": _f(c.get("volume"))})
    cs.sort(key=lambda x: x["t"])
    return cs
