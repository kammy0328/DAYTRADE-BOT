"""텔레그램 알림 종류별 받기/안 받기 (12-23 사용자 요청: '알림 계속 받기 안 받기 같은 버튼').

- 끌 수 있는 종류만 MUTABLE 에 있다. 장애·안전 경고(허용 IP 차단, 킬스위치, 연결 끊김 등)와 실거래 켜고 끄기는 끌 수 없다.
- 텔레그램 메시지의 '그만 받기' 버튼, 또는 앱 설정 > 텔레그램 알림에서 바꾼다. data/notify_mute.json 에 남아 재시작해도 유지.
"""
from __future__ import annotations

import json
import logging
from pathlib import Path

log = logging.getLogger("telegram.mute")

MUTABLE = {
    "FILL": "체결 알림 (봇 매수·매도)",
    "PAPER": "가상매매 수익 단계",
    "SAVE": "장기 모으기 매수",
    "SAVE_CASH": "장기 모으기 입금 안내",
    "MY": "내 주식 손절·익절·급등 확인",
    "GUARD": "안전장치 알림 (인버스 멈춤 등)",
    "LANE": "동전주·밤사이 보유 매매",
    "ALLOC": "자금 배분 제안",
    "ASSET": "자산 변동",
    "SUMMARY": "하루 요약 (16:10)",
    "WEEKLY": "주간 리포트",
    "UPDATE": "새 버전 알림 (지금 업데이트 버튼)",
}

_path: Path | None = None
_muted: set[str] | None = None


def _file() -> Path:
    global _path
    if _path is None:
        from config.settings import DATA_DIR
        _path = DATA_DIR / "notify_mute.json"
    return _path


def _load() -> set[str]:
    global _muted
    if _muted is None:
        try:
            _muted = {k for k in json.loads(_file().read_text(encoding="utf-8")) if k in MUTABLE}
        except (OSError, ValueError, TypeError):
            _muted = set()
    return _muted


def muted(kind: str) -> bool:
    return kind in MUTABLE and kind in _load()


def set_muted(kind: str, on: bool) -> bool:
    """on=True 면 그 종류를 안 받는다. 끌 수 없는 종류면 False."""
    if kind not in MUTABLE:
        return False
    m = _load()
    (m.add if on else m.discard)(kind)
    try:
        p = _file()
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(sorted(m)), encoding="utf-8")
    except OSError as e:
        log.warning("알림 설정 저장 실패: %r", e)
    return True


def view() -> list[dict]:
    m = _load()
    return [{"kind": k, "label": v, "on": k not in m} for k, v in MUTABLE.items()]


def keyboard(kind: str, is_muted: bool = False) -> dict | None:
    """메시지 아래 버튼: 받는 중이면 '그만 받기', 끈 뒤에는 '다시 받기'."""
    if kind not in MUTABLE:
        return None
    if is_muted:
        return {"inline_keyboard": [[{"text": "🔔 다시 받기", "callback_data": f"unmute:{kind}"}]]}
    return {"inline_keyboard": [[{"text": "🔕 이 알림 그만 받기", "callback_data": f"mute:{kind}"}]]}


def reset_for_test(path: Path | None = None) -> None:
    global _path, _muted
    _path, _muted = path, None
