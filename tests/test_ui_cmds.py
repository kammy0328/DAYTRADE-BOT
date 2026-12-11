"""화면(app.js)이 보내는 명령은 모두 서버 허용 목록에 있어야 한다 (12-11: 새 명령을 빠뜨려 '지원하지 않는 명령')."""
import re
from pathlib import Path

from ui.server import ALLOWED_CMDS

ROOT = Path(__file__).resolve().parents[1]


def test_app_js_commands_are_allowed():
    js = (ROOT / "ui" / "static" / "app.js").read_text(encoding="utf-8")
    used = set(re.findall(r'api(?:All)?\("([a-z_]+)"', js)) | set(re.findall(r'cmd: "([a-z_]+)"', js))
    assert used, "명령을 하나도 찾지 못함"
    assert used <= ALLOWED_CMDS, sorted(used - ALLOWED_CMDS)
