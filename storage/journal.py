"""매매 연구 일지: 나중에 매매법을 고치려고 모든 판단 근거를 한 줄씩 남긴다 (JSON Lines).

data/journal/{market}_{mode}_{YYYY-MM-DD}.jsonl  (날짜는 그 시장 현지 날짜)

k(종류)
- bar       감시·보유 종목의 확정 1분봉 + 지표 (VWAP, EMA9/20, ATR, RVOL, 체결강도)
- watch     1분마다 감시 종목표 (순위·등락·거래대금·점수·차단 사유)
- regime    1분마다 시장 필터 상태
- signal    전략 진입 신호 + 그 순간 특징값 + 막힌 이유
- entry     진입 주문 (판단가·현재가·호가·스프레드·수량·손절)
- skip      호가 차이 등으로 진입 포기
- fill      체결 (판단가 대비 틱 차이)
- exit      청산 결정 (사유·단계·고점·손절선)
- trade     거래 종료 요약 (보유 시간, 최대 이익·손실(MFE/MAE), R 배수, 진입 특징값)
- phase / auto / note  장 단계, 자동 판단 결과, 기타
"""
from __future__ import annotations

import json
import logging
from datetime import datetime
from pathlib import Path

log = logging.getLogger("journal")


def _clean(v):
    if isinstance(v, float):
        return round(v, 6)
    if isinstance(v, datetime):
        return v.isoformat()
    if isinstance(v, dict):
        return {k: _clean(x) for k, x in v.items()}
    if isinstance(v, (list, tuple)):
        return [_clean(x) for x in v]
    if hasattr(v, "value"):
        return v.value
    return v


JOURNAL_KEEP_DAYS = 120


class Journal:
    def __init__(self, base: Path, market: str, mode: str, tz, enabled: bool = True):
        self.base = Path(base)
        self.market = market
        self.mode = mode
        self.tz = tz
        self.enabled = enabled
        self._day: str | None = None
        self._fh = None

    def _file(self, now: datetime):
        day = now.astimezone(self.tz).date().isoformat()
        if day != self._day or self._fh is None:
            self.close()
            self.base.mkdir(parents=True, exist_ok=True)
            self._fh = open(self.base / f"{self.market.lower()}_{self.mode}_{day}.jsonl", "a", encoding="utf-8")
            self._day = day
            self._prune(day)
        return self._fh

    def _prune(self, day: str, keep_days: int = JOURNAL_KEEP_DAYS) -> None:
        """이 시장·모드의 오래된 일지 파일을 지운다 (매일 점검·재료 검증은 최근 몇 달만 쓴다)."""
        from datetime import date, timedelta
        try:
            cutoff = (date.fromisoformat(day) - timedelta(days=keep_days)).isoformat()
            for f in self.base.glob(f"{self.market.lower()}_{self.mode}_*.jsonl"):
                d = f.stem.rsplit("_", 1)[-1]
                if len(d) == 10 and d < cutoff:
                    f.unlink()
        except OSError:
            pass

    def write(self, now: datetime, kind: str, **data) -> None:
        if not self.enabled:
            return
        try:
            fh = self._file(now)
            fh.write(json.dumps({"t": now.isoformat(), "k": kind, **_clean(data)}, ensure_ascii=False) + "\n")
            fh.flush()
        except Exception as e:  # noqa: BLE001 — 일지 실패가 매매를 막으면 안 됨
            log.debug("journal write failed: %r", e)

    def close(self) -> None:
        if self._fh:
            try:
                self._fh.close()
            except OSError:
                pass
        self._fh = None
