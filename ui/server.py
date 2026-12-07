"""로컬 UI 서버 (aiohttp). 127.0.0.1 에만 바인딩한다.

GET  /               대시보드
GET  /api/snapshot   전체 스냅샷
POST /api/cmd        {"cmd": "...", "arg": ...}
GET  /ws             실시간 이벤트 푸시 (state/ticks/log/fill/signal/order/chart/kill/report/phase)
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
    def __init__(self, engine, host: str = "127.0.0.1", port: int = 8765):
        self.engine = engine
        self.host = host
        self.port = port
        # 같은 PC의 다른 프로그램이 명령을 보내지 못하도록 세션 토큰 사용
        self.token = secrets.token_urlsafe(16)
        self.app = web.Application()
        self.app.router.add_get("/", self.index)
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

    async def index(self, req: web.Request) -> web.StreamResponse:
        if not self._auth(req):
            return web.Response(status=403, text="이 창은 단타봇 프로그램에서만 열 수 있습니다.")
        html = (STATIC / "index.html").read_text(encoding="utf-8").replace("__UI_TOKEN__", self.token)
        return web.Response(text=html, content_type="text/html", headers={"Cache-Control": "no-store"})

    async def snapshot(self, req: web.Request) -> web.Response:
        if not self._auth(req):
            return web.Response(status=403)
        return web.Response(text=_dumps(self.engine.snapshot(light=False)), content_type="application/json")

    async def cmd(self, req: web.Request) -> web.Response:
        if not self._auth(req):
            return web.Response(status=403)
        body = await req.json()
        res = await self.engine.command(body.get("cmd", ""), body.get("arg"))
        return web.Response(text=_dumps(res), content_type="application/json")

    async def ws(self, req: web.Request) -> web.StreamResponse:
        if not self._auth(req):
            return web.Response(status=403)
        ws = web.WebSocketResponse(heartbeat=20)
        await ws.prepare(req)
        q = self.engine.events.subscribe()

        async def pump():
            while True:
                msg = await q.get()
                await ws.send_str(_dumps(msg))

        task = asyncio.create_task(pump())
        try:
            async for m in ws:
                if m.type == WSMsgType.TEXT:
                    try:
                        body = json.loads(m.data)
                        res = await self.engine.command(body.get("cmd", ""), body.get("arg"))
                        await ws.send_str(_dumps({"kind": "cmd_result", "data": res, "id": body.get("id")}))
                    except (ValueError, KeyError):
                        pass
                elif m.type in (WSMsgType.ERROR, WSMsgType.CLOSE):
                    break
        finally:
            task.cancel()
            self.engine.events.unsubscribe(q)
        return ws
