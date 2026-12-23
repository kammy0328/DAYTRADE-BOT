"""실거래 잠금 (2026-12-23 사용자 요청: 가상 매매가 안정될 때까지 실거래를 하지 않는다).

켜져 있으면 실제 돈으로 '새로 사는' 주문이 어디서도 나가지 않는다.
- 단타·동전주·중기 추세·밤사이 보유·주문 테스트 (토스), 코인 현물 (업비트)
- 예외: 장기 모으기 (12-23 사용자 '다시 사게 해'). 주문번호가 SAVER_PREFIX 로 시작하는 매수만 맨 아래에서 통과한다.
- 막는 곳은 두 겹: 주문을 보내는 맨 아래 (broker/toss_client.py, coin/upbit.py) 와 그 위의 매수 판단·실거래 승격
막지 않는 것: 가상 매매(페이퍼·후보·코인 가상) 전부, 실제 보유의 손절·익절·서버 비상 손절·사용자가 누른 매도, 주문 취소, 계좌 조회.

- 기본은 켜짐. 파일이 없거나 깨졌거나 읽지 못하면 켜진 것으로 본다. 끈 기록({"on": false})이 정확히 있을 때만 꺼진다.
- 상태는 사용자 폴더(data/live_lock.json)에 남아 다시 켜거나 업데이트해도 그대로다.
- 끄는 것은 앱 설정 화면에서만 된다 (텔레그램·자동 판단·AI 는 끌 수 없다).
"""
from __future__ import annotations

import json
import logging
import time
from pathlib import Path

log = logging.getLogger("live_lock")

REASON = "실거래 잠금"                                # 매수 보류 이유 (화면·일지)
CODE = "live-locked"
MSG = "실거래 잠금이 켜져 있어 실제 매수 주문을 내지 않습니다 (설정 > 실거래 잠금)"
CONFIRM = "해제"                                     # 끌 때 사용자가 직접 적는 말
SAVER_PREFIX = "sav-"                                # 장기 모으기 매수 주문번호 (잠금 예외)


class LiveLock:
    def __init__(self, path: Path | None = None):
        self.path = Path(path) if path else None
        self.on = True
        self.at: float | None = None
        self._load()

    def _load(self) -> None:
        if self.path is None:
            return
        try:
            body = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return
        except (OSError, ValueError) as e:
            log.warning("실거래 잠금 상태를 읽지 못해 잠근 상태로 시작합니다: %r", e)
            return
        if isinstance(body, dict):
            self.on = body.get("on") is not False       # false 가 정확히 적혀 있을 때만 해제
            at = body.get("at")
            self.at = float(at) if isinstance(at, (int, float)) else None

    def _save(self, on: bool, at: float) -> None:
        if self.path is None:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps({"on": on, "at": at}), encoding="utf-8")
        tmp.replace(self.path)

    def lock(self) -> bool:
        """켜기. 지금 실행에는 바로 적용된다. 저장까지 됐으면 True."""
        self.on, self.at = True, time.time()
        try:
            self._save(True, self.at)
            return True
        except OSError as e:
            log.error("실거래 잠금 저장 실패: %r", e)
        try:                                             # 예전 '해제' 기록이 남으면 다시 켤 때 풀린 채 시작한다 → 지운다 (없으면 잠금)
            if self.path is not None:
                self.path.unlink(missing_ok=True)
            return True
        except OSError:
            return False

    def unlock(self) -> bool:
        """끄기. 저장하지 못하면 풀지 않는다 (화면과 다음 실행이 어긋나지 않게)."""
        at = time.time()
        try:
            self._save(False, at)
        except OSError as e:
            log.error("실거래 잠금 해제 저장 실패, 잠근 상태를 유지합니다: %r", e)
            return False
        self.on, self.at = False, at
        return True

    def view(self) -> dict:
        return {"on": self.on, "at": self.at}


_INST: LiveLock | None = None


def live_lock() -> LiveLock:
    global _INST
    if _INST is None:
        from config.settings import DATA_DIR
        _INST = LiveLock(DATA_DIR / "live_lock.json")
    return _INST


def set_instance(x: LiveLock | None) -> None:
    """테스트용."""
    global _INST
    _INST = x
