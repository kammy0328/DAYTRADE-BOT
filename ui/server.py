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

log = logging.getLogger("ui")
STATIC = Path(__file__).resolve().parent / "static"


def _dumps(o) -> str:
    return json.dumps(o, ensure_ascii=False, default=str)


class UIServer:
    def __init__(self, engines, host: str = "127.0.0.1", port: int = 8765):
        if not isinstance(engines, dict):
            engines = {engines.market: engines}
        self.engines: dict = engines
        self.host = host
        self.port = port
        # 같은 PC의 다른 프로그램이 명령을 보내지 못하도록 세션 토큰 사용
        self.token = secrets.token_urlsafe(16)
        self.app = web.Application()
        self.app.router.add_get("/", self.index)
        self.app.router.add_get("/api/markets", self.markets)
        self.app.router.add_get("/api/snapshot", self.snapshot)
        self.app.router.add_post("/api/cmd", self.cmd)
        self.app.router.add_get("/ws", self.ws)
        self.app.router.add_static("/static", STATIC, show_index=False)
        self.runner: web.AppRunner | None = None

    @property
    def url(self) -> str:
        return f"http://{self.host}:{self.port}/?t={self.token}"

    async def start(self) -> None:
        self.runner = web.AppRunner(self.app, access_log=None)
        await self.runner.setup()
        site = web.TCPSite(self.runner, self.host, self.port)
        await site.start()
        log.info("UI: %s", self.url)

    async def stop(self) -> None:
        if self.runner:
            await self.runner.cleanup()

    def _auth(self, req: web.Request) -> bool:
        return req.query.get("t") == self.token or req.headers.get("X-UI-Token") == self.token

    def _engine(self, m: str | None):
        if m and m.upper() in self.engines:
            return self.engines[m.upper()]
        return next(iter(self.engines.values()))

    async def index(self, req: web.Request) -> web.StreamResponse:
        if not self._auth(req):
            return web.Response(status=403, text="이 창은 단타봇 프로그램에서만 열 수 있습니다.")
        html = (STATIC / "index.html").read_text(encoding="utf-8").replace("__UI_TOKEN__", self.token)
        return web.Response(text=html, content_type="text/html", headers={"Cache-Control": "no-store"})

    async def markets(self, req: web.Request) -> web.Response:
        if not self._auth(req):
            return web.Response(status=403)
        out = [{"market": m, "label": e.prof.label, "phase": e.phase.value, "open": e._is_market_hours()}
               for m, e in self.engines.items()]
        return web.Response(text=_dumps(out), content_type="application/json")

    async def snapshot(self, req: web.Request) -> web.Response:
        if not self._auth(req):
            return web.Response(status=403)
        eng = self._engine(req.query.get("m"))
        return web.Response(text=_dumps(eng.snapshot(light=False)), content_type="application/json")

    async def cmd(self, req: web.Request) -> web.Response:
        if not self._auth(req):
            return web.Response(status=403)
        body = await req.json()
        res = await self._engine(body.get("market")).command(body.get("cmd", ""), body.get("arg"))
        return web.Response(text=_dumps(res), content_type="application/json")

    async def ws(self, req: web.Request) -> web.StreamResponse:
        if not self._auth(req):
            return web.Response(status=403)
        ws = web.WebSocketResponse(heartbeat=20)
        await ws.prepare(req)
        subs = {m: e.events.subscribe() for m, e in self.engines.items()}

        async def pump(m, q):
            while True:
                msg = await q.get()
                msg["m"] = m
                await ws.send_str(_dumps(msg))

        tasks = [asyncio.create_task(pump(m, q)) for m, q in subs.items()]
        try:
            async for msg in ws:
                if msg.type == WSMsgType.TEXT:
                    try:
                        body = json.loads(msg.data)
                        res = await self._engine(body.get("market")).command(body.get("cmd", ""), body.get("arg"))
                        await ws.send_str(_dumps({"kind": "cmd_result", "data": res, "id": body.get("id")}))
                    except (ValueError, KeyError):
                        pass
                elif msg.type in (WSMsgType.ERROR, WSMsgType.CLOSE):
                    break
        finally:
            for t in tasks:
                t.cancel()
            for m, q in subs.items():
                self.engines[m].events.unsubscribe(q)
        return ws
