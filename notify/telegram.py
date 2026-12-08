"""텔레그램 알림.

.env: TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID
- @BotFather 로 봇 생성 → 토큰 발급
- 봇에게 아무 메시지나 보낸 뒤 https://api.telegram.org/bot<TOKEN>/getUpdates 에서 chat.id 확인
"""
from __future__ import annotations

import asyncio
import logging
import time

import aiohttp

log = logging.getLogger("telegram")


class Notifier:
    def __init__(self, settings, mode: str, market_label: str = ""):
        self.market_label = market_label
        self.token = settings.secrets.telegram_bot_token
        self.chat_id = settings.secrets.telegram_chat_id
        self.enabled = bool(settings.notify.telegram_enabled and self.token and self.chat_id)
        self.mode = mode
        self._last: dict[str, float] = {}
        self._session: aiohttp.ClientSession | None = None
        self.sent: list[str] = []  # 최근 발송(테스트/UI 확인용)

    async def close(self) -> None:
        if self._session:
            await self._session.close()

    async def send(self, kind: str, text: str, throttle_s: float = 30.0) -> bool:
        now = time.monotonic()
        if throttle_s and now - self._last.get(kind, -1e9) < throttle_s:
            return False
        self._last[kind] = now
        tag = {"live": "실거래", "paper": "페이퍼", "demo": "데모"}.get(self.mode, self.mode)
        msg = f"[단타봇 {self.market_label + ' ' if self.market_label else ''}{tag}] {text}"
        self.sent.append(msg)
        self.sent = self.sent[-50:]
        if not self.enabled:
            if not getattr(self, "quiet", False):
                log.info("(텔레그램 미설정) %s", msg)
            return False
        if self._session is None:
            self._session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=8))
        try:
            async with self._session.post(f"https://api.telegram.org/bot{self.token}/sendMessage",
                                          json={"chat_id": self.chat_id, "text": msg,
                                                "disable_web_page_preview": True}) as r:
                if r.status != 200:
                    log.warning("텔레그램 전송 실패 %s", r.status)
                    return False
                return True
        except (aiohttp.ClientError, asyncio.TimeoutError) as e:
            log.warning("텔레그램 전송 오류 %r", e)
            return False

    def fire(self, kind: str, text: str, throttle_s: float = 30.0) -> None:
        try:
            asyncio.get_running_loop().create_task(self.send(kind, text, throttle_s))
        except RuntimeError:
            pass
