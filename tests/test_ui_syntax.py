"""화면 스크립트 문법 검사 (12-11: 같은 이름 상수를 두 번 선언해 화면 전체가 멈출 뻔함). node 가 있을 때만."""
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.skipif(shutil.which("node") is None, reason="node 없음")
def test_app_js_parses():
    r = subprocess.run([shutil.which("node"), "--check", str(ROOT / "ui" / "static" / "app.js")], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr[-800:]
