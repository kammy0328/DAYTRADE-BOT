"""찌꺼기 파일 정리 (12-11). 켜진 뒤 한 번, 그 뒤 하루 한 번.

지우는 것 (다시 받거나 다시 만들 수 있는 것만)
- data/update: 예전 설치 파일·설치 기록. 지금 버전·그 직전 버전(되돌리기용)·최신 버전 설치 파일은 남긴다
  받다 끊긴 .part, 다른 버전의 시작 점검 표시
- 예전 버전이 프로그램 폴더 옆 data 에 쓰던 시세 캐시·로그 (12-07 에 사용자 폴더로 옮겨 이제 안 씀)
  → 키 금고(vault.bin)·작은 기록 DB·.env 는 건드리지 않는다
- data 의 날짜 붙은 지난 로그(bot.log.날짜)는 30일, 매매 일지(journal)·하루 보고서는 120일 지난 것만

지우지 않는 것: 키(keys.bin)·설정·매매 기록 DB·자동 판단 성적표·시세 캐시(리플레이에 씀)·최근 일지
"""
from __future__ import annotations

import logging
import re
import shutil
import sys
import time
from datetime import date, timedelta
from pathlib import Path

log = logging.getLogger("cleanup")

SETUP_RE = re.compile(r"^DaytradeBot-Setup-(\d+(?:\.\d+)+)\.(exe|log|log\.retry|rollback\.log|restore\.log)$")
LOG_DAYS = 30
JOURNAL_DAYS = 120
LEGACY_JUNK = ("daytrade_cache.sqlite3", "daytrade_us_cache.sqlite3")      # 시세 캐시 (지금은 사용자 폴더에 새로 쌓음
DATE_RE = re.compile(r"(\d{4}-\d{2}-\d{2})")


def _ver(v: str) -> tuple:
    try:
        return tuple(int(x) for x in v.split("."))
    except ValueError:
        return ()


def _rm(p: Path, stats: dict) -> None:
    try:
        size = p.stat().st_size if p.is_file() else sum(f.stat().st_size for f in p.rglob("*") if f.is_file())
        if p.is_dir():
            shutil.rmtree(p)
        else:
            p.unlink()
        stats["n"] += 1
        stats["bytes"] += size
    except OSError as e:
        # 12-25: 지우지 못해도 아무 기록이 없어, PC 에 지난 설치 파일(1.1.169~171)이 왜 남는지 알 수 없었다
        stats.setdefault("fail", []).append(f"{p.name} ({type(e).__name__})")


def update_dir(upd: Path, build: str, latest: str, stats: dict) -> None:
    """설치 파일: 지금 버전 · 그 직전 버전 · 최신 버전만 남긴다. 업데이트가 진행 중(pending)이면 손대지 않음."""
    if not upd.is_dir() or (upd / "pending.json").exists():
        return
    vers = sorted({m.group(1) for p in upd.iterdir() if (m := SETUP_RE.match(p.name)) and p.suffix == ".exe"},
                  key=_ver)
    older = [v for v in vers if _ver(v) and _ver(build) and _ver(v) < _ver(build)]
    keep = {build, latest} | set(older[-1:])
    for p in upd.iterdir():
        m = SETUP_RE.match(p.name)
        if m and m.group(1) not in keep:
            _rm(p, stats)
        elif p.suffix == ".part" and time.time() - p.stat().st_mtime > 3600:
            _rm(p, stats)
        elif p.name.startswith("health-") and not any(p.name.startswith(f"health-{k}.") for k in keep if k):
            _rm(p, stats)


def legacy_dir(old: Path, data_dir: Path, stats: dict) -> None:
    """예전 프로그램 폴더 옆 data: 시세 캐시·로그만 (키 금고·기록 DB 는 남김)."""
    if not old.is_dir() or old.resolve() == data_dir.resolve():
        return
    if not ((data_dir / "keys.bin").exists() or (data_dir / "vault.bin").exists()):
        return                                       # 아직 옮겨 오기 전이면 손대지 않음
    for p in old.iterdir():
        n = p.name
        if any(n == j or n.startswith(j + "-") for j in LEGACY_JUNK) or n == "bot.log" or n.startswith("bot.log."):
            _rm(p, stats)


def dated(folder: Path, pattern: str, days: int, stats: dict, today: date) -> None:
    if not folder.is_dir():
        return
    cut = today - timedelta(days=days)
    for p in folder.glob(pattern):
        m = DATE_RE.search(p.name)
        if m:
            try:
                if date.fromisoformat(m.group(1)) < cut:
                    _rm(p, stats)
            except ValueError:
                pass


def run(build: str, latest: str = "", today: date | None = None, data_dir: Path | None = None,
        app_dir: Path | None = None) -> dict:
    from config.settings import APP_DIR, DATA_DIR
    data_dir = data_dir or DATA_DIR
    today = today or date.today()
    stats = {"n": 0, "bytes": 0}
    update_dir(data_dir / "update", build, latest, stats)
    if app_dir is not None or getattr(sys, "frozen", False):
        legacy_dir((app_dir or APP_DIR) / "data", data_dir, stats)
    dated(data_dir, "bot.log.*", LOG_DAYS, stats, today)
    for sub in ("journal", "journal_cand", "journal_penny"):
        dated(data_dir / sub, "*.jsonl", JOURNAL_DAYS, stats, today)
    dated(data_dir / "reports", "*.html", JOURNAL_DAYS, stats, today)
    try:
        from backtest.market_replay import cleanup_temp
        cleanup_temp()
    except Exception:  # noqa: BLE001
        pass
    if stats["n"]:
        log.info("찌꺼기 파일 %d개 정리 (%.0f MB)", stats["n"], stats["bytes"] / 1e6)
    if stats.get("fail"):
        log.info("찌꺼기 파일 %d개는 지우지 못했습니다 (다음에 다시): %s", len(stats["fail"]), ", ".join(stats["fail"][:5]))
    return stats
