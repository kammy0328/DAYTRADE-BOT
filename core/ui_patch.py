"""화면만 바뀐 업데이트: 프로그램을 다시 켜지 않고 화면 파일(ui/static)만 바꿔 끼운다.

- 빌드가 version.json 에 code_hash(매매 코드 지문)와 ui.zip(화면 파일 묶음)을 같이 올린다.
- 새 버전의 code_hash 가 지금 실행 중인 프로그램과 같으면 매매 코드는 그대로라는 뜻 → ui.zip 만 받아
  data/ui_patch/ui-<버전>/ 에 풀고, 화면 서버가 그 폴더를 쓰게 바꾼 뒤 창만 새로고침한다.
- 나중에 매매 코드가 바뀐 버전을 설치하면 지문이 달라져 이 폴더는 쓰지 않고 지운다 (설치본 화면 파일로 돌아감).
"""
from __future__ import annotations

import io
import json
import logging
import shutil
import zipfile
from pathlib import Path

from config.settings import DATA_DIR

log = logging.getLogger("ui_patch")

NEED = ("index.html", "app.js", "app.css")
ALLOWED = (".html", ".js", ".css", ".png", ".ico", ".svg", ".woff", ".woff2", ".ttf", ".otf", ".json", ".map", ".txt")
MAX_BYTES = 30 * 1024 * 1024


def _dir() -> Path:
    return DATA_DIR / "ui_patch"


def _ver(v) -> tuple:
    try:
        return tuple(int(x) for x in str(v).split("."))
    except ValueError:
        return ()


def state() -> dict:
    try:
        return json.loads((_dir() / "state.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def active(code_hash: str | None, build_version: str) -> tuple[Path, str] | None:
    """지금 프로그램에 맞는 화면 패치가 있으면 (폴더, 버전). 지문이 다르거나 설치본보다 오래됐으면 None."""
    st = state()
    if not code_hash or st.get("code_hash") != code_hash or not st.get("dir"):
        return None
    if _ver(st.get("version")) <= _ver(build_version):
        return None
    d = _dir() / st["dir"]
    if not all((d / f).is_file() for f in NEED):
        return None
    return d, str(st["version"])


def cleanup(code_hash: str | None, build_version: str) -> None:
    """지금 프로그램에 안 맞는 패치 폴더를 지운다 (매매 코드가 바뀐 버전을 설치한 뒤)."""
    root = _dir()
    if not root.is_dir():
        return
    keep = active(code_hash, build_version)
    for p in root.iterdir():
        if p.is_dir() and (keep is None or p.resolve() != keep[0].resolve()):
            shutil.rmtree(p, ignore_errors=True)
    if keep is None:
        (root / "state.json").unlink(missing_ok=True)


def apply(data: bytes, version: str, code_hash: str) -> Path:
    """ui.zip 내용을 새 폴더에 풀고 state.json 을 바꾼다. 문제가 있으면 예외 (이전 화면 그대로)."""
    zf = zipfile.ZipFile(io.BytesIO(data))
    total = 0
    files: list[tuple[str, zipfile.ZipInfo]] = []
    for info in zf.infolist():
        name = info.filename.replace("\\", "/").lstrip("/")
        if info.is_dir() or name.endswith("/") or not name:      # Windows 압축은 폴더 항목을 'fonts\' 로 남기기도 함
            continue
        parts = name.split("/")
        ok_ext = name.lower().endswith(ALLOWED) or parts[-1].upper().startswith("LICENSE")   # 확장자 없는 라이선스 문서
        if not name or ".." in parts or ":" in name or not ok_ext:
            raise ValueError(f"화면 묶음에 허용되지 않은 파일: {info.filename}")
        total += info.file_size
        if total > MAX_BYTES:
            raise ValueError("화면 묶음이 너무 큽니다")
        files.append((name, info))
    names = {n for n, _ in files}
    miss = [f for f in NEED if f not in names]
    if miss:
        raise ValueError(f"화면 묶음에 꼭 필요한 파일이 없습니다: {', '.join(miss)}")
    root = _dir()
    root.mkdir(parents=True, exist_ok=True)
    dest = root / f"ui-{version}"
    tmp = root / f".tmp-{version}"
    shutil.rmtree(tmp, ignore_errors=True)
    for name, info in files:
        out = tmp / name
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(zf.read(info))
    shutil.rmtree(dest, ignore_errors=True)
    tmp.rename(dest)
    st = root / "state.json"
    tmp_st = root / "state.json.tmp"
    tmp_st.write_text(json.dumps({"version": version, "code_hash": code_hash, "dir": dest.name}), encoding="utf-8")
    tmp_st.replace(st)
    for p in root.iterdir():                              # 예전 패치 폴더 정리
        if p.is_dir() and p.name != dest.name:
            shutil.rmtree(p, ignore_errors=True)
    log.info("화면 업데이트 적용: v%s", version)
    return dest
