"""같은 토스 계좌를 쓰는 엔진끼리 '이 종목은 누가 거래 중인지' 표시.

메인 단타와 동전주 탭이 둘 다 실거래일 때만 쓰인다 (가상 매매는 계좌를 건드리지 않음).
- 동전주 탭(실거래)은 주문을 내기 전에 종목을 자기 것으로 표시하고, 보유·주문이 없어지면 푼다.
- 메인 단타는 표시된 종목을 잔고 대조·인수·신규 매수에서 뺀다 (남의 보유를 자기 것으로 가져가지 않게).
- 동전주 탭은 자기 표시 종목만 인수한다 (메인 단타 보유를 가져가지 않게).
- 주문 체결 알림(웹소켓)은 표시된 주인 엔진으로 보낸다.
파일(claims.json)에 남겨 프로그램을 다시 켜도 첫 잔고 대조 전에 주인을 안다.
"""
from __future__ import annotations

import json
import logging
import threading
from pathlib import Path

log = logging.getLogger("claims")
MAIN = "main"


class Claims:
    def __init__(self, path: Path | None = None):
        self.path = Path(path) if path else None
        self.by: dict[str, dict[str, str]] = {}          # 시장 → {종목: 주인}
        self._lock = threading.Lock()
        self._load()

    def _load(self) -> None:
        if self.path is None:
            return
        try:
            body = json.loads(self.path.read_text(encoding="utf-8"))
            self.by = {m: {str(s): str(o) for s, o in v.items()} for m, v in (body.get("by") or {}).items()}
        except (OSError, ValueError, AttributeError):
            self.by = {}

    def _save(self) -> None:
        if self.path is None:
            return
        try:
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps({"by": self.by}, ensure_ascii=False), encoding="utf-8")
            tmp.replace(self.path)
        except OSError as e:
            log.warning("종목 주인 표시 저장 실패: %s", e)

    def set(self, owner: str, market: str, symbols) -> None:
        """owner 의 표시를 symbols 로 맞춘다 (없어진 것은 풀고 새로 생긴 것은 표시)."""
        want = set(symbols)
        with self._lock:
            cur = self.by.setdefault(market, {})
            changed = False
            for s, o in list(cur.items()):
                if o == owner and s not in want:
                    del cur[s]
                    changed = True
            for s in want:
                if cur.get(s) is None:
                    cur[s] = owner
                    changed = True
            if changed:
                self._save()

    def claim(self, owner: str, market: str, symbol: str) -> bool:
        """비어 있거나 이미 내 것이면 표시하고 True, 다른 엔진 것이면 False."""
        with self._lock:
            cur = self.by.setdefault(market, {})
            o = cur.get(symbol)
            if o is not None and o != owner:
                return False
            if o is None:
                cur[symbol] = owner
                self._save()
            return True

    def release(self, owner: str, market: str, symbol: str) -> None:
        with self._lock:
            cur = self.by.get(market, {})
            if cur.get(symbol) == owner:
                del cur[symbol]
                self._save()

    def clear(self, owner: str) -> None:
        with self._lock:
            changed = False
            for cur in self.by.values():
                for s, o in list(cur.items()):
                    if o == owner:
                        del cur[s]
                        changed = True
            if changed:
                self._save()

    def owner(self, market: str, symbol: str) -> str | None:
        return self.by.get(market, {}).get(symbol)

    def mine(self, owner: str, market: str) -> set[str]:
        return {s for s, o in self.by.get(market, {}).items() if o == owner}

    def others(self, owner: str, market: str) -> set[str]:
        return {s for s, o in self.by.get(market, {}).items() if o != owner}


_INST: Claims | None = None


def claims() -> Claims:
    global _INST
    if _INST is None:
        from config.settings import DATA_DIR
        _INST = Claims(DATA_DIR / "claims.json")
    return _INST


def set_instance(c: Claims | None) -> None:
    """테스트용: 파일 없는 표시판으로 바꿔 끼운다."""
    global _INST
    _INST = c
