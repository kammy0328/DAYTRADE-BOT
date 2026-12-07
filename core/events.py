"""엔진 → UI/알림 이벤트 버스 (asyncio Queue 기반 fan-out)."""
from __future__ import annotations

import asyncio
from collections import deque
from typing import Any


class EventBus:
    def __init__(self, history: int = 300):
        self._subs: set[asyncio.Queue] = set()
        self.log_history: deque = deque(maxlen=history)

    def subscribe(self, maxsize: int = 2000) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue(maxsize=maxsize)
        self._subs.add(q)
        return q

    def unsubscribe(self, q: asyncio.Queue) -> None:
        self._subs.discard(q)

    def publish(self, kind: str, data: Any) -> None:
        msg = {"kind": kind, "data": data}
        if kind == "log":
            self.log_history.append(data)
        for q in list(self._subs):
            try:
                q.put_nowait(msg)
            except asyncio.QueueFull:
                # 느린 소비자는 가장 오래된 메시지를 버린다 (UI 전용)
                try:
                    q.get_nowait()
                    q.put_nowait(msg)
                except (asyncio.QueueEmpty, asyncio.QueueFull):
                    pass
