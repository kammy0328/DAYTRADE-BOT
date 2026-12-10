"""매매 프로그램 코드의 지문 (화면 파일·테스트·문서 제외).

빌드할 때 build_info.json 과 version.json 에 같이 넣는다. 새 버전과 지금 버전의 지문이 같으면 '화면만 바뀐 업데이트'라
프로그램을 다시 켜지 않고 화면 파일만 바꿔 끼운다 (core/ui_patch.py).
"""
from __future__ import annotations

import hashlib
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SKIP_PREFIX = ("ui/static/", "tests/", "research/")
SKIP_SUFFIX = (".md",)


def shipped(paths: list[str]) -> list[str]:
    return sorted(p for p in paths if not p.startswith(SKIP_PREFIX) and not p.endswith(SKIP_SUFFIX))


def code_hash(root: Path = ROOT, paths: list[str] | None = None) -> str:
    if paths is None:
        out = subprocess.run(["git", "ls-files", "-z"], cwd=root, capture_output=True, check=True).stdout
        paths = [p for p in out.decode("utf-8").split("\0") if p]
    h = hashlib.sha256()
    for p in shipped(paths):
        f = root / p
        if not f.is_file():
            continue
        h.update(p.encode("utf-8") + b"\0")
        h.update(f.read_bytes().replace(b"\r\n", b"\n"))     # Windows 체크아웃 줄바꿈과 상관없이 같게
        h.update(b"\0")
    return h.hexdigest()


if __name__ == "__main__":
    sys.stdout.write(code_hash())
