"""같은 경고가 주기마다 반복될 때 로그를 덜 쌓기 (2026-12-23 점검).

허용 IP 차단 중 지수·랭킹 조회가 몇 초마다 같은 403 으로 실패해 14분 동안 경고가 500줄 가까이 쌓였다.
같은 key 의 경고는 처음 한 번, 그 뒤로는 every_s 초에 한 번만 (그동안 몇 번 더 났는지 붙여) 남긴다.
성공하면 ok() 로 다시 처음부터 센다. 화면·알림·매매 판단에는 영향이 없다 (로그만).
12-24: 화면 카드용 INFO 줄('지수 표시값 조회 실패')도 같은 식으로 줄이도록 level 을 받는다 (기본 WARNING).
"""
from __future__ import annotations

import logging
import time
from typing import Callable


class RepeatWarn:
    def __init__(self, logger: logging.Logger, every_s: float = 600.0, now: Callable[[], float] = time.monotonic,
                 level: int = logging.WARNING):
        self.log = logger
        self.every_s = every_s
        self.level = level
        self._now = now
        self._last: dict[str, float] = {}
        self._muted: dict[str, int] = {}

    def warn(self, key: str, msg: str, *args) -> None:
        t = self._now()
        last = self._last.get(key)
        if last is not None and t - last < self.every_s:
            self._muted[key] = self._muted.get(key, 0) + 1
            return
        n = self._muted.pop(key, 0)
        self._last[key] = t
        if self.level != logging.WARNING:
            self.log.log(self.level, msg + (f" (같은 오류 {n}번 더)" if n else ""), *args)
        elif n:
            self.log.warning(msg + f" (같은 오류 {n}번 더)", *args)
        else:
            self.log.warning(msg, *args)

    def ok(self, key: str) -> None:
        self._last.pop(key, None)
        self._muted.pop(key, None)
