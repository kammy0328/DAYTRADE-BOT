"""텔레그램 원격 조작: 폰에서 킬스위치·포지션 종료·상태 확인.

- 금고에 저장한 chat id 에서 온 메시지만 받는다. 다른 사람이 봇을 찾아 말을 걸어도 무시.
- 프로그램이 꺼져 있는 동안 쌓인 명령은 버린다 (켜자마자 예전 /close 가 실행되는 사고 방지).
- /close 는 60초 안에 /confirm 을 한 번 더 보내야 실행된다.

명령: /status /kill /unkill /close /confirm /help
"""
from __future__ import annotations

import asyncio
import logging
import time

import aiohttp

log = logging.getLogger("telegram.control")

HELP = ("단타봇 원격 조작\n"
        "/status 오늘 손익·보유 종목·상태\n"
        "/stop 자동 매매 정지 (국내·미국 신규 매수 중단)\n"
        "/go 자동 매매 시작\n"
        "/close 보유 포지션 전부 시장가 종료 (60초 안에 /confirm 필요)\n"
        "그 밖의 글은 봇에게 묻기로 답합니다 (예: 지금 왜 안 사?). /new 대화 새로 시작")


class TelegramControl:
    def __init__(self, token: str, chat_id: str, engines: dict, session_factory=None, api_base: str | None = None):
        self.token = token
        self.chat_id = str(chat_id).strip()
        self.engines = engines
        self.on_ask = None            # async (q, clear) -> dict: 명령이 아닌 글은 '봇에게 묻기'로 (Runner 가 설정)
        self.base = api_base or f"https://api.telegram.org/bot{token}"
        self._sf = session_factory or (lambda: aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=40)))
        self._session: aiohttp.ClientSession | None = None
        self._offset: int | None = None
        self._close_until = 0.0
        self._started = time.time()
        self._task: asyncio.Task | None = None
        self.enabled = bool(token and self.chat_id)

    # ------------------------------------------------------------------ 수명
    def start(self) -> None:
        if self.enabled and self._task is None:
            self._task = asyncio.create_task(self._loop(), name="telegram-control")

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):
                pass
        if self._session:
            await self._session.close()

    async def _api(self, method: str, **params):
        if self._session is None:
            self._session = self._sf()
        async with self._session.post(f"{self.base}/{method}", json=params) as r:
            body = await r.json(content_type=None)
            if not body.get("ok"):
                raise RuntimeError(f"telegram {method}: {body.get('description')}")
            return body.get("result")

    async def reply(self, text: str) -> None:
        for i in range(2):                    # 일시적인 네트워크 지연(12-09 TimeoutError)이면 한 번 더
            try:
                await self._api("sendMessage", chat_id=self.chat_id, text=text, disable_web_page_preview=True)
                return
            except Exception as e:  # noqa: BLE001
                if i:
                    log.warning("텔레그램 답장 실패 %r", e)
                else:
                    await asyncio.sleep(2)

    async def _skip_backlog(self) -> None:
        """꺼져 있던 동안 쌓인 업데이트는 실행하지 않고 건너뛴다."""
        res = await self._api("getUpdates", offset=-1, timeout=0)
        self._offset = (res[-1]["update_id"] + 1) if res else None

    async def _loop(self) -> None:
        backoff = 2.0
        while True:
            try:
                if self._offset is None:
                    await self._skip_backlog()
                    if self._offset is None:
                        self._offset = 0
                upd = await self._api("getUpdates", offset=self._offset, timeout=25,
                                      allowed_updates=["message"])
                backoff = 2.0
                for u in upd or []:
                    self._offset = u["update_id"] + 1
                    await self.handle(u.get("message") or {})
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001 — 네트워크 끊김 등: 잠깐 쉬고 다시
                log.warning("텔레그램 수신 오류 %r", e)
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 60.0)

    # ------------------------------------------------------------------ 명령 처리
    async def handle(self, msg: dict) -> str | None:
        chat = str((msg.get("chat") or {}).get("id", ""))
        text = (msg.get("text") or "").strip()
        if chat != self.chat_id or not text:
            return None                                  # 등록 안 된 대화는 답도 하지 않음
        if msg.get("date", 0) < self._started - 5:
            return None
        if not text.startswith("/") or text.split()[0].split("@")[0].lower() in ("/ask", "/q", "/new"):
            if self.on_ask is None:
                return None
            cmd0 = text.split()[0].split("@")[0].lower() if text.startswith("/") else ""
            q = text.split(None, 1)[1] if cmd0 in ("/ask", "/q") and len(text.split(None, 1)) > 1 else ("" if cmd0 else text)
            # 답이 오래 걸릴 수 있어 따로 돌린다 (그동안 /stop 같은 명령도 받게)
            asyncio.ensure_future(self._ask(q, cmd0 == "/new"))
            return "(묻기)"
        cmd = text.split()[0].split("@")[0].lower()
        out = await self._dispatch(cmd)
        if out:
            await self.reply(out)
        return out

    async def _ask(self, q: str, clear: bool) -> None:
        try:
            if clear:
                await self.on_ask("", True)
                await self.reply("대화를 새로 시작합니다. 궁금한 걸 그냥 보내세요.")
                return
            if not q.strip():
                await self.reply("물어볼 내용을 함께 보내세요. 예: 지금 왜 안 사?")
                return
            r = await self.on_ask(q, False)
            await self.reply(r.get("answer") if r.get("ok") else f"답을 받지 못했습니다: {r.get('msg')}")
        except Exception as e:  # noqa: BLE001
            log.warning("텔레그램 묻기 실패 %r", e)

    async def _all(self, cmd: str) -> None:
        for e in self.engines.values():
            await e.command(cmd)

    async def _dispatch(self, cmd: str) -> str:
        if cmd in ("/start", "/help"):
            return HELP
        if cmd == "/status":
            return self.status_text()
        if cmd in ("/kill", "/stop"):
            await self._all("halt")
            return "자동 매매를 정지했습니다. 국내·미국 신규 매수를 멈추고 미체결 매수를 취소했습니다. 다시 시작: /go"
        if cmd in ("/unkill", "/start_trading", "/go"):
            await self._all("unhalt")
            return "자동 매매를 다시 시작합니다."
        if cmd == "/close":
            n = sum(len(e.pf.positions) for e in self.engines.values())
            if n == 0:
                return "보유 포지션이 없습니다."
            self._close_until = time.monotonic() + 60
            return f"보유 {n}종목을 시장가로 모두 종료합니다. 60초 안에 /confirm 을 보내면 실행합니다."
        if cmd == "/confirm":
            if time.monotonic() > self._close_until:
                return "확인할 종료 요청이 없습니다. 먼저 /close 를 보내세요."
            self._close_until = 0.0
            await self._all("close_all")
            return "포지션 종료 주문을 냈습니다. 자동 매매는 계속 돌아갑니다 (멈추려면 /stop)."
        return "모르는 명령입니다.\n\n" + HELP

    def status_text(self) -> str:
        from core.market import fmt_money
        lines = []
        for m, e in self.engines.items():
            r = e.risk
            state = ("정지됨" if r.manual_pause else r.auto_hold or
                     ("일일 손실 한도 도달" if r.kill.active else "자동 매매 중"))
            lines.append(f"[{e.prof.label}] {e.phase.label} · {state}")
            lines.append(f"  오늘 손익 {fmt_money(m, e.pf.daily_pnl(), signed=True)} · 전략 {e.auto_label()}")
            for sym, p in e.pf.positions.items():
                lines.append(f"  {p.name or sym} {p.qty}주 평가 {fmt_money(m, p.unrealized(), signed=True)}")
        return "\n".join(lines) or "실행 중인 엔진이 없습니다."
