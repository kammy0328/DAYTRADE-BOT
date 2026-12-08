"""시작할 때 설치 상태 점검: 빠지거나 깨진 파일, 시간대 파일, 꼭 필요한 모듈, 화면 파일.

예전에 업데이트 설치가 꼬여 일부 파일이 빠진 채로 켜지지 않은 적이 있다. 빌드 때 설치 폴더의 파일 목록(크기 포함)을
install_manifest.json 으로 남겨 두고, 켤 때마다 그대로 있는지 본다. 문제가 있으면 화면 위쪽 안내와
'다시 설치' 버튼(최신 설치 파일을 받아 같은 버전이라도 다시 설치)으로 이어진다.
"""
from __future__ import annotations

import importlib
import json
import logging
import sys
from pathlib import Path

log = logging.getLogger("selfcheck")

MODULES = ("intel.materials", "backtest.auto_tune", "backtest.market_replay", "execution.asset_track",
           "execution.insights", "coin.kimp", "coin.positioning", "notify.daily_summary")
UI_FILES = ("index.html", "app.js", "app.css")


def app_dir() -> Path:
    return Path(sys.executable).resolve().parent if getattr(sys, "frozen", False) else Path(__file__).resolve().parent.parent


def check_manifest(base: Path) -> tuple[int, list[str]]:
    """설치 목록과 비교: (빠지거나 크기가 다른 파일 수, 예시 몇 개). 목록이 없으면 (0, [])."""
    man = base / "install_manifest.json"
    try:
        body = json.loads(man.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return 0, []
    bad = []
    for f in body.get("files") or []:
        p = base / f["p"]
        try:
            if p.stat().st_size != int(f["s"]):
                bad.append(f["p"])
        except OSError:
            bad.append(f["p"])
    return len(bad), bad[:5]


def run(static_dir: Path | None = None) -> list[str]:
    """문제 목록 (사람이 읽는 문장). 빈 목록이면 정상."""
    issues: list[str] = []
    base = app_dir()
    n, ex = check_manifest(base)
    if n:
        issues.append(f"설치 파일 {n}개가 없거나 깨졌습니다 (예: {', '.join(ex)})")
    try:
        from zoneinfo import ZoneInfo
        ZoneInfo("Asia/Seoul")
        ZoneInfo("America/New_York")
    except Exception as e:  # noqa: BLE001
        issues.append(f"시간대 파일을 읽지 못했습니다 ({type(e).__name__}). 내장 규칙으로 대신 돌고 있습니다")
    for m in MODULES:
        try:
            importlib.import_module(m)
        except Exception as e:  # noqa: BLE001
            issues.append(f"구성 요소 {m} 를 불러오지 못했습니다 ({type(e).__name__})")
    if static_dir is not None:
        miss = [f for f in UI_FILES if not (Path(static_dir) / f).exists()]
        if miss:
            issues.append(f"화면 파일이 없습니다: {', '.join(miss)}")
    for i in issues:
        log.warning("설치 점검: %s", i)
    return issues
