"""로컬 UI 서버 (aiohttp). 127.0.0.1 에만 바인딩한다.

엔진이 시장별(국내 KR / 미국 US)로 여러 개일 수 있다. 모든 요청은 ?m=KR|US 로 시장을 고른다.

GET  /               대시보드
GET  /api/markets    실행 중인 시장 목록
GET  /api/snapshot   전체 스냅샷 (?m=)
POST /api/cmd        {"cmd": "...", "arg": ..., "market": "KR"}
GET  /ws             실시간 이벤트 푸시. 메시지마다 "m"(시장) 태그
"""
from __future__ import annotations

import asyncio
import json
import logging
import secrets
from pathlib import Path

from aiohttp import WSMsgType, web

from core.repeat_log import first_warn
from core.tasks import spawn

log = logging.getLogger("ui")
STATIC = Path(__file__).resolve().parent / "static"


def _finite(o, path: str = "", found: list | None = None):
    """nan · inf 를 None 으로 바꾼 사본. found 에는 그 값이 있던 자리를 5개까지 적는다."""
    if isinstance(o, float):
        if o != o or o in (float("inf"), float("-inf")):
            if found is not None and len(found) < 5:
                found.append(path or "(값)")
            return None
        return o
    if isinstance(o, dict):
        return {k: _finite(v, f"{path}.{k}" if path else str(k), found) for k, v in o.items()}
    if isinstance(o, (list, tuple)):
        return [_finite(v, f"{path}[{i}]", found) for i, v in enumerate(o)]
    return o


def _dumps(o) -> str:
    """화면으로 보내는 JSON. nan · inf 는 JSON 에 없는 값이라 그대로 나가면 브라우저가 응답 전체를 읽지 못해 그 화면이 비어 버린다
    (12-25: 기본 json.dumps 는 NaN 을 그대로 쓴다). 그런 값이 있으면 빈 값(null)으로 바꾸고, 어디에 있었는지 기록한다."""
    try:
        return json.dumps(o, ensure_ascii=False, default=str, allow_nan=False)
    except ValueError:
        found: list = []
        clean = _finite(o, "", found)
        if found:
            first_warn(log, "화면으로 보내는 값에 숫자가 아닌 값(nan·inf)이 있어 빈 값으로 바꿨습니다: %s", ", ".join(found),
                       key="nan:" + found[0], every_s=3600)
        return json.dumps(clean, ensure_ascii=False, default=str, allow_nan=False)


def _jr(data=None, **kw) -> web.Response:
    """web.json_response 와 같되 위의 _dumps 로 쓴다."""
    return web.json_response(data, dumps=_dumps, **kw)


# 사용자가 할 수 있는 것: 킬스위치 켜기/끄기, 포지션 종료(전체/종목), 차트 종목 선택
ALLOWED_CMDS = {"halt", "unhalt", "close_all", "close", "select", "set_capital", "test_order", "save_config", "reset_paper", "unblock",
                "refresh_account", "my_sell", "my_hold", "my_stop", "my_hide", "my_insight", "analyze", "search"}


_STATIC_DIR = [STATIC]       # 화면만 업데이트하면 data/ui_patch/ui-<버전> 으로 바뀐다 (core/ui_patch.py)


def static_dir() -> Path:
    return _STATIC_DIR[0]


def set_static_dir(p: Path) -> None:
    _STATIC_DIR[0] = Path(p)


def _asset_ver() -> str:
    d = static_dir()
    try:
        return str(int(max((d / f).stat().st_mtime for f in ("app.js", "app.css", "index.html")))) + (
            "" if d == STATIC else f"-{d.name}")
    except OSError:
        return "0"


async def _static(req: web.Request) -> web.StreamResponse:
    base = static_dir().resolve()
    p = (base / req.match_info.get("tail", "")).resolve()
    if base not in p.parents or not p.is_file():
        raise web.HTTPNotFound()
    return web.FileResponse(p)


@web.middleware
async def _no_cache(req: web.Request, handler):
    resp = await handler(req)
    if req.path.startswith("/static/") and req.path.endswith((".js", ".css", ".html")):
        resp.headers["Cache-Control"] = "no-cache"
    return resp


class Gate:
    """키 보관 문지기. 예전에는 시작 암호 잠금이었고, 지금은 암호 없이 Windows 암호화(keys.bin)로 연다.

    - keys.bin 이 있으면 바로 연다 (잠금 화면 없음)
    - 예전 금고(vault.bin)만 있으면 마지막으로 한 번 암호를 받아 keys.bin 으로 옮기고 금고를 지운다
    - 둘 다 없으면 처음 설정 (키만 입력, 암호 없음)
    이 PC 에서 Windows 암호화를 쓸 수 없으면 예전처럼 시작 암호로 동작한다."""

    def __init__(self, vault=None, env_path: Path | None = None, mode: str = "demo", store=None):
        self.vault = vault
        self.env_path = env_path
        self.mode = mode
        self.store = store if (store is not None and store.available()) else None
        self.error = ""
        self.secrets: dict | None = None if (vault is not None or self.store is not None) else {}
        self._evt = asyncio.Event()
        if self.secrets is not None:
            self._evt.set()
        elif self.store is not None and self.store.exists():
            try:
                self.secrets = self.store.load()
                self._evt.set()
            except Exception as e:  # noqa: BLE001
                self.error = str(e)

    @property
    def unlocked(self) -> bool:
        return self.secrets is not None

    @property
    def needs_password(self) -> bool:
        """키를 바꿀 때 암호가 필요한지 (Windows 암호화를 못 쓰는 PC 만)."""
        return self.store is None and self.vault is not None

    def status(self) -> dict:
        if self.unlocked:
            return {"state": "unlocked", "pw": self.needs_password}
        from core.vault import env_secrets
        env = env_secrets(self.env_path) if self.env_path else {}
        has_vault = self.vault is not None and self.vault.exists()
        return {"state": "locked" if has_vault else "setup", "mode": self.mode,
                "migrate": has_vault and self.store is not None, "pw": self.store is None,
                "lock_s": round(self.vault.locked_for()) if self.vault else 0, "fails": self.vault.failures() if self.vault else 0,
                "pw_len": self.vault.pw_len() if self.vault else 0, "error": self.error,
                "env_keys": sorted(env)}

    async def wait(self) -> dict:
        await self._evt.wait()
        return self.secrets or {}

    async def save_keys(self, keys: dict, password: str = "", clear: tuple = ()) -> dict:
        """설정 화면에서 키 저장 (텔레그램·AI·허용 IP). Windows 암호화를 쓰면 암호 없이. clear: 지울 키."""
        loop = asyncio.get_running_loop()
        if self.store is not None:
            try:
                await loop.run_in_executor(None, lambda: self.store.save(keys, clear=tuple(clear)))
            except Exception as e:  # noqa: BLE001
                return {"ok": False, "msg": f"키 저장 실패: {e}"}
            return {"ok": True}
        if self.vault is None or not self.vault.exists():
            return {"ok": False, "msg": "키 보관함이 없어 저장할 수 없습니다 (처음 설정을 먼저 마치세요)"}
        from core.vault import VaultError
        try:
            await loop.run_in_executor(None, self.vault.change, password, password, keys)
        except VaultError as e:
            return {"ok": False, "msg": f"시작 암호 확인 실패: {e}"}
        return {"ok": True}

    async def setup(self, password: str, fields: dict) -> dict:
        from core.keystore import KEYS
        from core.vault import env_secrets, scrub_env
        if self.vault is not None and self.vault.exists():
            return {"ok": False, "msg": "이미 키가 저장돼 있습니다"}
        data = env_secrets(self.env_path) if self.env_path else {}
        data.update({k: str(v).strip() for k, v in fields.items() if k in KEYS and str(v or "").strip()})
        if self.mode in ("paper", "live") and not (data.get("client_id") and data.get("client_secret")):
            return {"ok": False, "msg": "토스 Client ID 와 Client Secret 을 입력하세요"}
        loop = asyncio.get_running_loop()
        try:
            if self.store is not None:
                await loop.run_in_executor(None, lambda: self.store.save(data, replace=True))
            else:
                await loop.run_in_executor(None, self.vault.create, password, data)
        except Exception as e:  # noqa: BLE001
            return {"ok": False, "msg": str(e)}
        scrubbed = scrub_env(self.env_path) if self.env_path else 0
        self.secrets = data
        self._evt.set()
        return {"ok": True, "scrubbed": scrubbed}

    async def unlock(self, password: str) -> dict:
        from core.vault import VaultError, VaultLocked
        try:
            data = await asyncio.get_running_loop().run_in_executor(None, self.vault.unlock, password)
        except VaultLocked as e:
            return {"ok": False, "msg": f"암호를 여러 번 틀려 잠겼습니다. {int(e.seconds)}초 후 다시 시도하세요",
                    "lock_s": int(e.seconds)}
        except VaultError as e:
            return {"ok": False, "msg": str(e), "fails": self.vault.failures(), "lock_s": round(self.vault.locked_for())}
        if self.store is not None:                       # 마지막 암호 입력: 키를 Windows 암호화로 옮기고 금고는 지운다
            try:
                await asyncio.get_running_loop().run_in_executor(None, lambda: self.store.save(data, replace=True))
                from core.keystore import retire_vault
                retire_vault(self.vault.path.parent)
            except Exception as e:  # noqa: BLE001
                self.error = f"키 옮기기 실패, 이번엔 암호로 계속합니다: {e}"
        self.secrets = data
        self._evt.set()
        return {"ok": True}


class UIServer:
    def __init__(self, engines=None, host: str = "127.0.0.1", port: int = 8765, gate: Gate | None = None):
        if engines is not None and not isinstance(engines, dict):
            engines = {engines.market: engines}
        self.engines: dict = engines or {}
        self.gate = gate or Gate()
        self.on_allowed_ip = None    # async (body) -> dict: 토스 허용 IP 보기·바꾸기 (Runner 가 설정)
        self.on_update = None        # async (apply: bool) -> dict (Runner 가 설정)
        self.on_telegram = None      # async (body: dict) -> dict (Runner 가 설정)
        self.on_pc = None            # async (body: dict) -> dict: 설정 > PC 운영 (자동 업데이트·자동 실행·백업)
        self.on_intel = None         # async (body: dict) -> dict : 설정 > AI·재료
        self.alloc = None            # execution.allocation.Allocator
        self.on_market_mode = None   # async (market, paper) -> dict (Runner 가 설정)
        self.on_paper = None         # async (market, on|None) -> dict: 실거래 옆 페이퍼 켜기·끄기 (Runner 가 설정)
        self.paper: dict = {}        # 시장 → 실거래 옆에서 따로 도는 페이퍼 엔진 (화면 키는 "KR_P" 처럼)
        self.cand: dict = {}         # 시장 → 후보 전략 페이퍼 엔진 (화면 키는 "KR_C")
        self.assets = None           # 전체 자산 기록 (Runner 가 설정)
        self.on_review = None        # async (force) -> dict: 주간 AI 진단 지금 실행 (Runner 가 설정)
        self.on_explore = None       # async (body) -> dict: 조합 탐색 켜기/끄기 (Runner 가 설정)
        self.on_ask = None           # async (body) -> dict: 봇에게 묻기 (Claude)
        self.on_live_lock = None     # (body) -> dict : 실거래 잠금 (Runner 가 설정)
        self.extras = None           # 전체 탭에 붙일 것 (전체 자산·페이퍼 vs 실거래·양도차익): Runner 가 설정
        self.on_window = None        # (action: str) -> dict : 창 최소화·최대화·닫기 (pywebview 창일 때만)
        self.coin = None             # coin.kimp.KimpMonitor (Runner 가 설정)
        self.coin_fut = None         # coin.positioning.PositioningPaper (BTC)
        self.coin_fut_eth = None     # 같은 전략 ETH
        self.host = host
        self.port = port
        # 같은 PC의 다른 프로그램이 명령을 보내지 못하도록 세션 토큰 사용
        self.token = secrets.token_urlsafe(16)
        self.app = web.Application(middlewares=[_no_cache, self._lock_mw])
        self.app.router.add_get("/", self.index)
        self.app.router.add_get("/api/auth/status", self.auth_status)
        self.app.router.add_post("/api/auth/setup", self.auth_setup)
        self.app.router.add_post("/api/auth/unlock", self.auth_unlock)
        self.app.router.add_get("/api/report", self.report)
        self.app.router.add_post("/api/jserr", self.jserr)
        self.app.router.add_get("/api/window", self.window)
        self.app.router.add_post("/api/window", self.window)
        self.app.router.add_get("/api/update", self.update)
        self.app.router.add_post("/api/update", self.update)
        self.app.router.add_get("/api/markets", self.markets)
        self.app.router.add_get("/api/snapshot", self.snapshot)
        self.app.router.add_post("/api/cmd", self.cmd)
        self.app.router.add_get("/api/coin", self.coin_view)
        self.app.router.add_post("/api/coin", self.coin_view)
        self.app.router.add_get("/api/overview", self.overview)
        self.app.router.add_post("/api/alloc", self.alloc_post)
        self.app.router.add_post("/api/market_mode", self.market_mode)
        self.app.router.add_get("/api/live_lock", self.live_lock_api)
        self.app.router.add_post("/api/live_lock", self.live_lock_api)
        self.app.router.add_get("/api/trade", self.trade_api)
        self.app.router.add_post("/api/review", self.review_api)
        self.app.router.add_post("/api/explore", self.explore_api)
        self.app.router.add_post("/api/ask", self.ask_api)
        self.app.router.add_get("/api/lane", self.lane_api)
        self.app.router.add_post("/api/lane", self.lane_api)
        self.app.router.add_get("/api/trend", self.trend_api)
        self.app.router.add_post("/api/trend", self.trend_api)
        self.app.router.add_get("/api/penny", self.penny_api)
        self.app.router.add_post("/api/penny", self.penny_api)
        self.app.router.add_get("/api/advice", self.advice_api)
        self.app.router.add_post("/api/advice", self.advice_api)
        self.app.router.add_get("/api/upbit", self.upbit_api)
        self.app.router.add_post("/api/upbit", self.upbit_api)
        self.app.router.add_get("/api/paper", self.paper_api)
        self.app.router.add_post("/api/paper", self.paper_api)
        self.app.router.add_get("/api/allowed_ip", self.allowed_ip)
        self.app.router.add_post("/api/allowed_ip", self.allowed_ip)
        self.app.router.add_get("/api/telegram", self.telegram)
        self.app.router.add_post("/api/telegram", self.telegram)
        self.app.router.add_get("/api/pc", self.pc)
        self.app.router.add_post("/api/pc", self.pc)
        self.app.router.add_get("/api/intel", self.intel)
        self.app.router.add_post("/api/intel", self.intel)
        self.app.router.add_get("/ws", self.ws)
        self.app.router.add_get("/static/{tail:.+}", _static)
        self.runner: web.AppRunner | None = None

    @property
    def url(self) -> str:
        return f"http://{self.host}:{self.port}/?t={self.token}"

    async def start(self) -> None:
        self.runner = web.AppRunner(self.app, access_log=None)
        await self.runner.setup()
        site = web.TCPSite(self.runner, self.host, self.port)
        await site.start()
        log.info("UI: %s", self.url.split("?t=")[0] + ("?t=***" if "?t=" in self.url else ""))   # 접속 토큰은 로그에 남기지 않는다

    async def stop(self) -> None:
        if self.runner:
            await self.runner.cleanup()

    def attach(self, engines: dict) -> None:
        self.engines = engines

    @web.middleware
    async def _lock_mw(self, req: web.Request, handler):
        p = req.path
        if (p.startswith("/api/") and not p.startswith("/api/auth/") and p != "/api/window") or p == "/ws":
            if not self._auth(req):
                return web.Response(status=403)
            if not self.gate.unlocked:
                return _jr({"locked": True}, status=423)
            if not self.engines and p != "/api/markets":
                return _jr({"starting": True}, status=503)
        return await handler(req)

    async def jserr(self, req: web.Request) -> web.Response:
        """화면(JS) 오류를 bot.log 에 남긴다. 화면이 보내는 만큼만 (한 화면에서 같은 오류는 한 번)."""
        if not self._auth(req):
            return web.Response(status=403)
        try:
            b = await req.json()
        except Exception:  # noqa: BLE001
            b = {}
        n = getattr(self, "_jserr_n", 0)
        if n < 200:
            self._jserr_n = n + 1
            log.warning("화면 오류 [%s %s] %s", str(b.get("where", ""))[:20], str(b.get("view", ""))[:30],
                        str(b.get("msg", ""))[:600].replace("\n", " | "))
        return _jr({"ok": True})

    async def report(self, req: web.Request) -> web.Response:
        """그날 매매 보고서 (HTML). 날짜를 안 주면 오늘."""
        from storage.day_report import build_day_report
        e = self._engine(req.query.get("m"))
        day = req.query.get("day") or e.day.isoformat()
        jpath = e.journal.base / f"{e.market.lower()}_{e.mode}_{day}.jsonl"
        html_text = build_day_report(e.market, e.mode, day, e.db.trades_for_day(day), e.risk.capital, jpath,
                                     e.db.cumulative(), e.auto_label(), e.tuner.status if e.tuner else "",
                                     e.last_compare if day == e.day.isoformat() else "")
        return web.Response(text=html_text, content_type="text/html", headers={"Cache-Control": "no-store"})

    async def window(self, req: web.Request) -> web.Response:
        """잠금 화면에서도 쓰는 창 조절 (토큰 필요)."""
        if not self._auth(req):
            return web.Response(status=403)
        if self.on_window is None:
            return _jr({"windowed": False})
        action = ""
        if req.method == "POST":
            action = str((await req.json()).get("action", ""))
        return _jr(self.on_window(action))

    async def update(self, req: web.Request) -> web.Response:
        if self.on_update is None:
            return _jr({"available": False})
        return _jr(await self.on_update(req.method == "POST", req.query.get("refresh") == "1",
                                                      req.query.get("now") == "1", req.query.get("force") == "1"))

    async def market_mode(self, req: web.Request) -> web.Response:
        if not self._auth(req):
            return web.Response(status=403)
        if self.on_market_mode is None:
            return _jr({"ok": False, "msg": "이 실행에서는 바꿀 수 없습니다"})
        body = await req.json()
        return _jr(await self.on_market_mode(str(body.get("market", "US")), bool(body.get("paper"))))

    async def live_lock_api(self, req: web.Request) -> web.Response:
        """실거래 잠금: 상태(GET) · 켜기/끄기(POST {on, confirm}). 끄기는 확인 문구가 맞아야 한다."""
        if not self._auth(req):
            return web.Response(status=403)
        if self.on_live_lock is None:
            return _jr({"ok": False, "msg": "이 실행에서는 바꿀 수 없습니다"})
        body = {}
        if req.method == "POST":
            try:
                body = await req.json()
            except ValueError:
                body = None
            if not isinstance(body, dict) or "on" not in body:
                return _jr({"ok": False, "msg": "잘못된 요청"})
        return _jr(await self.on_live_lock(body))

    async def telegram(self, req: web.Request) -> web.Response:
        if not self._auth(req):
            return web.Response(status=403)
        if self.on_telegram is None:
            return _jr({"ok": False, "msg": "이 실행에서는 텔레그램을 설정할 수 없습니다"})
        body = await req.json() if req.method == "POST" else {"action": "status"}
        return _jr(await self.on_telegram(body))

    async def pc(self, req: web.Request) -> web.Response:
        if not self._auth(req):
            return web.Response(status=403)
        if self.on_pc is None:
            return _jr({"ok": False, "msg": "이 실행에서는 바꿀 수 없습니다"})
        try:
            body = await req.json() if req.method == "POST" else {"action": "status"}
        except ValueError:
            body = {"action": "status"}
        return _jr(await self.on_pc(body if isinstance(body, dict) else {"action": "status"}))

    async def intel(self, req: web.Request) -> web.Response:
        if not self._auth(req):
            return web.Response(status=403)
        if self.on_intel is None:
            return _jr({"ok": False, "msg": "이 실행에서는 설정할 수 없습니다"})
        body = await req.json() if req.method == "POST" else {"action": "status"}
        return _jr(await self.on_intel(body))

    async def allowed_ip(self, req: web.Request) -> web.Response:
        """설정 > 토스 허용 IP: 지금 값·이 PC 공인 IP 보기 / 바꾸기."""
        if not self._auth(req):
            return web.Response(status=403)
        if self.on_allowed_ip is None:
            return _jr({"ok": False, "msg": "이 실행에서는 바꿀 수 없습니다"})
        body = await req.json() if req.method == "POST" else {"action": "status"}
        return _jr(await self.on_allowed_ip(body))

    async def auth_status(self, req: web.Request) -> web.Response:
        if not self._auth(req):
            return web.Response(status=403)
        return _jr(self.gate.status())

    async def auth_setup(self, req: web.Request) -> web.Response:
        if not self._auth(req):
            return web.Response(status=403)
        body = await req.json()
        pw, pw2 = str(body.get("password", "")), str(body.get("password2", ""))
        if self.gate.store is None and pw != pw2:            # 암호는 Windows 암호화를 못 쓰는 PC 에서만
            return _jr({"ok": False, "msg": "두 암호가 다릅니다"})
        return _jr(await self.gate.setup(pw, body.get("fields") or {}))

    async def auth_unlock(self, req: web.Request) -> web.Response:
        if not self._auth(req):
            return web.Response(status=403)
        body = await req.json()
        return _jr(await self.gate.unlock(str(body.get("password", ""))))

    def _auth(self, req: web.Request) -> bool:
        return req.query.get("t") == self.token or req.headers.get("X-UI-Token") == self.token

    def _resolve(self, m: str | None):
        """화면의 시장 키 → 엔진. "KR_P" 는 실거래 옆 국내 페이퍼 (꺼져 있으면 None)."""
        k = (m or "").upper()
        if k.endswith("_P"):
            return (self.paper or {}).get(k[:-2])
        if k.endswith("_C"):
            return (getattr(self, "cand", None) or {}).get(k[:-2])
        if k.endswith("_N"):                 # 동전주 탭
            return self._penny_engines().get(k[:-2])
        if k in self.engines:
            return self.engines[k]
        return next(iter(self.engines.values()))

    def _engine(self, m: str | None):
        e = self._resolve(m)
        if e is None:
            raise web.HTTPConflict(text=_dumps({"ok": False, "off": True, "msg": "페이퍼가 꺼져 있습니다"}),
                                   content_type="application/json")
        return e

    def _penny_engines(self) -> dict:
        pl = getattr(self, "penny", None)
        return dict(getattr(pl, "engines", None) or {})

    def _all_engines(self) -> dict:
        out = dict(self.engines)
        out.update({f"{m}_P": e for m, e in (self.paper or {}).items()})
        out.update({f"{m}_C": e for m, e in (getattr(self, "cand", None) or {}).items()})
        out.update({f"{m}_N": e for m, e in self._penny_engines().items()})
        return out

    async def review_api(self, req: web.Request) -> web.Response:
        if not self._auth(req):
            return web.Response(status=403)
        if self.on_review is None:
            return _jr({"ok": False, "msg": "이 실행에서는 할 수 없습니다"})
        return web.Response(text=_dumps(await self.on_review(True)), content_type="application/json")

    async def explore_api(self, req: web.Request) -> web.Response:
        """조합 탐색 켜기/끄기."""
        if not self._auth(req):
            return web.Response(status=403)
        if getattr(self, "on_explore", None) is None:
            return _jr({"ok": False, "msg": "이 실행에서는 할 수 없습니다"})
        try:
            body = await req.json()
        except ValueError:
            body = {}
        return web.Response(text=_dumps(await self.on_explore(body)), content_type="application/json")

    async def lane_api(self, req: web.Request) -> web.Response:
        """코인 현물·선물 탭: 보기(GET k=spot|fut) · 다시 계산 · 운용 몫(POST)."""
        if not self._auth(req):
            return web.Response(status=403)
        hub = getattr(self, "crypto", None)
        if hub is None:
            return _jr({"ok": False, "msg": "아직 준비 중입니다"})
        if req.method == "GET":
            ln = hub.spot if req.query.get("k") == "spot" else hub.fut
            return web.Response(text=_dumps(ln.view()), content_type="application/json")
        body = await req.json()
        ln = hub.spot if body.get("k") == "spot" else hub.fut
        act = body.get("action")
        if act == "retune":
            spawn(hub.retune(force=True))
            return _jr({"ok": True, "msg": "다시 계산을 시작했습니다 (처음엔 기록을 받느라 몇 분)"})
        if act == "reset":
            return _jr(ln.reset_paper())
        if act == "share":
            try:
                v = float(body.get("value"))
            except (TypeError, ValueError):
                return _jr({"ok": False, "msg": "숫자를 넣으세요"})
            if not 0.01 <= v <= 0.5:
                return _jr({"ok": False, "msg": "1% ~ 50% 사이로 넣으세요"})
            ln.st["share"], ln.st["capital"] = v, 0.0
            ln.ensure_capital()
            ln.save()
            return _jr({"ok": True})
        return _jr({"ok": False, "msg": "알 수 없는 요청"})

    async def advice_api(self, req: web.Request) -> web.Response:
        """대시보드 '자산 배분 판단': 보기(GET) · 보유 현금 넣기 · 다시 판단(POST)."""
        if not self._auth(req):
            return web.Response(status=403)
        fn = getattr(self, "on_advice", None)
        if fn is None:
            return _jr({"ok": False, "msg": "이 실행에서는 쓸 수 없습니다"})
        body = await req.json() if req.method == "POST" else {}
        res = await fn(body)
        if req.method == "GET":
            res["alerts"], self.advice_alerts = getattr(self, "advice_alerts", []) or [], []
        return web.Response(text=_dumps(res), content_type="application/json")

    async def penny_api(self, req: web.Request) -> web.Response:
        """동전주 탭: 상태 보기 (GET) · 총자산 중 쓸 몫 (POST {m, share})."""
        if not self._auth(req):
            return web.Response(status=403)
        pl = getattr(self, "penny", None)
        if pl is None:
            return _jr({"ok": False, "msg": "토스 연결 뒤에 켜집니다"})
        if req.method == "GET":
            return web.Response(text=_dumps({m: pl.view(m) for m in ("KR", "US")}), content_type="application/json")
        body = await req.json()
        try:
            share = float(body.get("share"))
        except (TypeError, ValueError):
            return _jr({"ok": False, "msg": "숫자를 넣으세요"})
        m = str(body.get("m") or "KR").upper().replace("_N", "")
        if m not in ("KR", "US"):
            return _jr({"ok": False, "msg": "시장을 알 수 없습니다"})
        r = pl.set_share(m, share)
        if r.get("ok"):
            spawn(pl.ensure())
        return _jr(r)

    async def trend_api(self, req: web.Request) -> web.Response:
        """중기 추세 (국내·미국): 상태 (GET) · 총자산 중 쓸 몫 (POST {m, share})."""
        if not self._auth(req):
            return web.Response(status=403)
        tr = getattr(self, "trend", None)
        if tr is None:
            return _jr({"ok": False, "msg": "토스 연결 뒤에 켜집니다"})
        ov = getattr(self, "overnight", None)
        if req.method == "GET":
            d = {m: tr.view(m) for m in ("KR", "US")}
            if ov is not None:
                d["ON"] = ov.view()
            kq = getattr(self, "overnight_kq", None)
            if kq is not None:
                d["ONQ"] = kq.view()
            return web.Response(text=_dumps(d), content_type="application/json")
        body = await req.json()
        key = str(body.get("m") or "").upper()
        tgt = ov if key == "ON" else getattr(self, "overnight_kq", None) if key == "ONQ" else None
        if tgt is not None:
            try:
                return _jr(tgt.set_share(float(body.get("share"))))
            except (TypeError, ValueError):
                return _jr({"ok": False, "msg": "숫자를 넣으세요"})
        try:
            share = float(body.get("share"))
        except (TypeError, ValueError):
            return _jr({"ok": False, "msg": "숫자를 넣으세요"})
        m = str(body.get("m") or "KR").upper()
        if m not in ("KR", "US"):
            return _jr({"ok": False, "msg": "시장을 알 수 없습니다"})
        return _jr(tr.set_share(m, share))

    async def upbit_api(self, req: web.Request) -> web.Response:
        """설정 > 업비트: 상태 · 키 저장(Windows 암호화) · 연결 확인."""
        if not self._auth(req):
            return web.Response(status=403)
        hub = getattr(self, "crypto", None)
        if req.method == "GET" or hub is None:
            up = getattr(hub, "upbit", None)
            return _jr({"ok": True, "ready": bool(up and up.ready), "verified": bool(hub and hub.upbit_ok),
                                      "access": (up.access[:4] + "…") if up and up.access else ""})
        body = await req.json()
        if body.get("action") == "test":
            return _jr(await hub.check_upbit())
        a, sct = str(body.get("access") or "").strip(), str(body.get("secret") or "").strip()
        if not (20 <= len(a) <= 100 and 20 <= len(sct) <= 100) or any(ch.isspace() for ch in a + sct):
            return _jr({"ok": False, "msg": "키 형식이 이상합니다 (공백 없이 그대로 붙여 넣으세요)"})
        r = await self.gate.save_keys({"upbit_access_key": a, "upbit_secret_key": sct}, str(body.get("password") or ""))
        if not r["ok"]:
            return _jr(r)
        hub.set_keys(a, sct)
        return _jr(await hub.check_upbit())

    async def ask_api(self, req: web.Request) -> web.Response:
        if not self._auth(req):
            return web.Response(status=403)
        if self.on_ask is None:
            return _jr({"ok": False, "msg": "이 실행에서는 할 수 없습니다"})
        try:
            body = await req.json()
        except Exception:  # noqa: BLE001
            body = {}
        return web.Response(text=_dumps(await self.on_ask(body if isinstance(body, dict) else {})), content_type="application/json")

    async def trade_api(self, req: web.Request) -> web.Response:
        """지난 거래 다시 보기 (m=KR|US|KR_P.., day, s, entry)."""
        if not self._auth(req):
            return web.Response(status=403)
        e = self._engine(req.query.get("m"))
        q = req.query
        return web.Response(text=_dumps(e.trade_view(q.get("day", ""), q.get("s", ""), q.get("entry", ""))),
                            content_type="application/json")

    async def paper_api(self, req: web.Request) -> web.Response:
        """실거래 옆 페이퍼: GET 상태 / POST {market: KR|US|COIN, on: true|false}."""
        if not self._auth(req):
            return web.Response(status=403)
        if self.on_paper is None:
            return _jr({"ok": False, "msg": "이 실행에서는 바꿀 수 없습니다"})
        if req.method == "POST":
            body = await req.json()
            return _jr(await self.on_paper(str(body.get("market", "")), bool(body.get("on"))))
        out = {}
        for m in (*self.engines.keys(), "COIN"):
            out[m] = await self.on_paper(m, None)
        return _jr(out)

    async def index(self, req: web.Request) -> web.StreamResponse:
        if not self._auth(req):
            return web.Response(status=403, text="이 창은 단타봇 프로그램에서만 열 수 있습니다.")
        html = (static_dir() / "index.html").read_text(encoding="utf-8").replace("__UI_TOKEN__", self.token)
        # 화면 파일이 바뀌면 주소도 바뀌게 (창이 예전 app.js/app.css 를 캐시로 쓰지 않도록)
        html = html.replace("/static/app.css", f"/static/app.css?v={_asset_ver()}") \
                   .replace("/static/app.js", f"/static/app.js?v={_asset_ver()}")
        return web.Response(text=html, content_type="text/html", headers={"Cache-Control": "no-store"})

    async def markets(self, req: web.Request) -> web.Response:
        if not self._auth(req):
            return web.Response(status=403)
        out = [{"market": m, "label": e.prof.label, "phase": e.phase.value, "open": e._is_market_hours(),
                "mode": e.mode, "paper_on": m in (self.paper or {}), "cand_on": m in (self.cand or {}),
                "cand_label": ((self.cand or {}).get(m).cand or {}).get("label") if m in (self.cand or {}) else None}
               for m, e in self.engines.items()]
        pl = getattr(self, "penny", None)
        pens = self._penny_engines()
        will = pl is not None and getattr(getattr(pl, "r", None), "_shared", None) is not None   # 토스 연결 실행이면 곧 켜진다
        for m, me in self.engines.items():                  # 동전주 탭: 국내·미국 뒤에 (켜지는 중이어도 탭은 바로 보이게)
            e = pens.get(m)
            if e is None and not will:
                continue
            src = e or me
            out.append({"market": f"{m}_N", "label": f"{me.prof.label} 동전주", "phase": src.phase.value,
                        "open": src._is_market_hours(), "mode": e.mode if e is not None else "paper", "paper_on": False,
                        "cand_on": False, "penny": True, "base": m, "starting": e is None,
                        "lane": e.lane_info() if e is not None and e.lane_info is not None else None})
        return web.Response(text=_dumps(out), content_type="application/json")

    async def coin_view(self, req: web.Request) -> web.Response:
        if not self._auth(req):
            return web.Response(status=403)
        if self.coin is None:
            return _jr({"status": "준비 중"})
        if req.method == "POST":
            body = await req.json()
            futs = [f for f in (self.coin_fut, self.coin_fut_eth) if f]
            if body.get("reset"):                      # 코인 페이퍼 기록 초기화 (김프 헤지 + 선물)
                n = sum(x.reset()["n"] for x in [self.coin, *futs])
                logging.getLogger("coin").warning("코인 페이퍼 기록을 초기화했습니다 (%d건)", n)
                return _jr({"ok": True, "n": n})
            try:
                v = float(body.get("notional"))
            except (TypeError, ValueError):
                return _jr({"ok": False, "msg": "숫자를 입력하세요"})
            if body.get("which") == "fut" and futs:
                res = [f.set_notional(v) for f in futs]          # BTC·ETH 같은 금액
                return _jr(res[0])
            return _jr(self.coin.set_notional(v))
        snap = self.coin.snapshot()
        snap["fut"] = self.coin_fut.snapshot() if self.coin_fut else None
        snap["futs"] = [f.snapshot() for f in (self.coin_fut, self.coin_fut_eth) if f]
        return web.Response(text=_dumps(snap), content_type="application/json")

    async def overview(self, req: web.Request) -> web.Response:
        """전체 현황: 주식(국내·미국) + 코인(김프·선물) 전략별 오늘·누적 손익. 금액은 원화로 맞춘다."""
        if not self._auth(req):
            return web.Response(status=403)
        from coin.overview import build_overview
        # 실거래 옆 페이퍼도 전략별 현황에 넣는다 (자금 배분 판단은 실거래만 봄)
        hub = getattr(self, "crypto", None)
        ov = build_overview(self._all_engines(), self.coin, [f for f in (self.coin_fut, self.coin_fut_eth) if f],
                            lanes=(hub.spot, hub.fut) if hub is not None else None)
        ov["alloc"] = self.alloc.view() if self.alloc is not None else {"items": []}
        from backtest.auto_tune import proof
        ov["proof"] = {m: proof(m) for m in ("KR", "US")}
        extras = getattr(self, "extras", None)
        if extras is not None:
            ov.update(extras())
        else:
            ov["assets"] = self.assets.view() if self.assets is not None else None
        return web.Response(text=_dumps(ov), content_type="application/json")

    async def alloc_post(self, req: web.Request) -> web.Response:
        """자금 배분 제안: 나중에(3일 숨김) / 적용함(수익 덜어 두기 기준점 갱신) / 지금 다시 점검."""
        if not self._auth(req):
            return web.Response(status=403)
        if self.alloc is None:
            return _jr({"ok": False, "msg": "준비 중"})
        body = await req.json()
        key = str(body.get("key", ""))
        if body.get("dismiss"):
            return _jr(self.alloc.dismiss(key, float(body.get("days", 3))))
        if body.get("decline"):
            return _jr(self.alloc.decline(key))
        if "auto" in body:
            return _jr({**self.alloc.set_auto(bool(body["auto"])), **self.alloc.view()})
        if body.get("applied"):
            item = next((i for i in self.alloc.items if i["key"] == key), None)
            sweep = ((item or {}).get("action") or {}).get("sweep")
            if sweep is not None:
                self.alloc.mark_swept("KR", float(sweep))
            self.alloc.items = [i for i in self.alloc.items if i["key"] != key]
            return _jr({"ok": True})
        if body.get("refresh") and self.engines:
            self.alloc.check(self.engines, self.coin, [f for f in (self.coin_fut, self.coin_fut_eth) if f])
        return _jr({"ok": True, **self.alloc.view()})

    async def snapshot(self, req: web.Request) -> web.Response:
        if not self._auth(req):
            return web.Response(status=403)
        eng = self._engine(req.query.get("m"))
        return web.Response(text=_dumps(eng.snapshot(light=False)), content_type="application/json")

    async def cmd(self, req: web.Request) -> web.Response:
        if not self._auth(req):
            return web.Response(status=403)
        body = await req.json()
        cmd = body.get("cmd", "")
        if cmd not in ALLOWED_CMDS:
            return _jr({"ok": False, "msg": "지원하지 않는 명령"})
        if body.get("market") == "all":      # 킬스위치·포지션 종료는 국내·미국 동시에
            eng = list(self.engines.values())
            if cmd == "close_all":           # 실제 계좌 보유 정리: 실거래로 올라간 동전주 탭도 같이
                eng += [e for e in self._penny_engines().values() if getattr(e, "lane_live", False)]
            rs = [await e.command(cmd, body.get("arg")) for e in eng]
            res = {"ok": all(r.get("ok") for r in rs)}
        else:
            res = await self._engine(body.get("market")).command(cmd, body.get("arg"))
        return web.Response(text=_dumps(res), content_type="application/json")

    async def ws(self, req: web.Request) -> web.StreamResponse:
        if not self._auth(req):
            return web.Response(status=403)
        ws = web.WebSocketResponse(heartbeat=20)
        await ws.prepare(req)
        pumps: dict[str, tuple] = {}         # 화면 키 → (엔진, 구독 큐, 전달 작업)

        async def pump(m, q):
            while True:
                msg = await q.get()
                msg["m"] = m
                await ws.send_str(_dumps(msg))

        def sync() -> None:
            """페이퍼를 켜고 끄거나 모드가 바뀌어 엔진이 달라지면 구독도 맞춘다 (연결을 다시 맺지 않아도 되게)."""
            cur = self._all_engines()
            for k in list(pumps):
                e, q, t = pumps[k]
                if cur.get(k) is not e:
                    t.cancel()
                    e.events.unsubscribe(q)
                    del pumps[k]
            for k, e in cur.items():
                if k not in pumps:
                    q = e.events.subscribe()
                    pumps[k] = (e, q, asyncio.create_task(pump(k, q)))

        async def watch() -> None:
            while True:
                sync()
                await asyncio.sleep(1.0)

        sync()
        watcher = asyncio.create_task(watch())
        try:
            async for msg in ws:
                if msg.type == WSMsgType.TEXT:
                    try:
                        body = json.loads(msg.data)
                        e = self._resolve(body.get("market"))
                        res = await e.command(body.get("cmd", ""), body.get("arg")) if e is not None else \
                            {"ok": False, "msg": "페이퍼가 꺼져 있습니다"}
                        await ws.send_str(_dumps({"kind": "cmd_result", "data": res, "id": body.get("id")}))
                    except (ValueError, KeyError):
                        pass
                elif msg.type in (WSMsgType.ERROR, WSMsgType.CLOSE):
                    break
        finally:
            watcher.cancel()
            for e, q, t in pumps.values():
                t.cancel()
                e.events.unsubscribe(q)
        return ws
