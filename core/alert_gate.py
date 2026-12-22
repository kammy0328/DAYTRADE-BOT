"""계속되는 장애 알림을 한 번만 보내기 (2026-12-23: '허용 IP 가 아닌 곳에서 토큰 발급' 텔레그램이 1분마다 왔다).

한 장애(key)가 시작되면 한 번, 같은 장애가 이어지면 하루에 한 번만 다시 알리고, 풀리면 한 번 알린다.
- 풀렸다 막혔다를 반복하면 30분에 한 번보다 자주 알리지 않는다.
- 파일에 남겨 프로그램을 껐다 켜도 같은 장애를 새 장애로 알리지 않는다.
"""
from __future__ import annotations

import json
import logging
import time
from pathlib import Path
from typing import Callable

log = logging.getLogger("alert_gate")

REMIND_S = 24 * 3600.0
MIN_GAP_S = 30 * 60.0


class AlertGate:
    def __init__(self, path: Path | None = None, now: Callable[[], float] = time.time):
        self.path = Path(path) if path else None
        self.now = now
        self.st: dict[str, dict] = {}
        try:
            body = json.loads(self.path.read_text(encoding="utf-8")) if self.path else {}
            self.st = {str(k): {"open": bool(v["open"]), "told": bool(v["told"]), "sent": float(v["sent"])}
                       for k, v in body.items()}
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            self.st = {}

    def _save(self) -> None:
        if self.path is None:
            return
        try:
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self.st), encoding="utf-8")
            tmp.replace(self.path)
        except OSError as e:
            log.debug("알림 상태 저장 실패: %r", e)

    def is_open(self, key: str) -> bool:
        return bool((self.st.get(key) or {}).get("open"))

    def open(self, key: str) -> bool:
        """장애가 있다 (반복해서 불러도 된다). 지금 알려야 하면 True."""
        x = self.st.setdefault(key, {"open": False, "told": False, "sent": 0.0})
        changed = not x["open"]
        if changed:
            x["open"], x["told"] = True, False
        gone = self.now() - x["sent"]
        due = gone < 0 or gone >= (REMIND_S if x["told"] else MIN_GAP_S)      # gone < 0: PC 시계가 뒤로 감
        if due:
            x["told"], x["sent"] = True, self.now()
        if due or changed:
            self._save()
        return due

    def close(self, key: str) -> bool:
        """풀렸다. 시작을 알린 장애였으면 True (풀렸다고 한 번 알린다)."""
        x = self.st.get(key)
        if not x or not x["open"]:
            return False
        told = x["told"]
        x["open"], x["told"] = False, False
        self._save()
        return told
