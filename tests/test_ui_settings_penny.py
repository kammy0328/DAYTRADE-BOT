"""12-23 설정 버튼이 동전주 탭(KR_N·US_N)에서 안 열리던 것: 주문 테스트 기본 종목 표에 그 키가 없어 오류가 났다.
- 화면: 기본 시장으로 보고, 한 칸이 오류가 나도 설정 창은 연다 (실제 브라우저로 재현·확인함).
- 서버: 화면 오류를 bot.log 에 남기는 /api/jserr."""
import json
import logging
import re
from pathlib import Path

from ui.server import UIServer

JS = (Path(__file__).resolve().parent.parent / "ui" / "static" / "app.js").read_text(encoding="utf-8")


def test_settings_handler_is_guarded_and_penny_safe():
    m = re.search(r'\$\("#btnSettings"\)\.addEventListener\("click", \(\) => \{(.+?)\n  \}\);', JS, re.S)
    body = m.group(1)
    assert "safe" in body and "showModal" in body and "try" in body
    assert 'replace(/_N$/, "")' in JS and "TEST_DEF[m0] ? m0" in JS


class _Req:
    def __init__(self, body):
        self.body = body

    async def json(self):
        return self.body


async def test_jserr_logs_once_per_call(caplog):
    srv = object.__new__(UIServer)
    srv._auth = lambda req: True
    with caplog.at_level(logging.WARNING, logger="ui"):
        r = await srv.jserr(_Req({"msg": "TypeError: x\nat tstRefresh", "where": "settings", "view": "stock/KR_N"}))
    assert json.loads(r.text)["ok"]
    assert any("화면 오류" in x.message and "tstRefresh" in x.message for x in caplog.records)
