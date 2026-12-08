"""동전주 탭은 켜지는 중에도 바로 보인다 (토스 연결 실행일 때). 데모처럼 연결이 없으면 안 보인다."""
import json
from types import SimpleNamespace

from ui.server import UIServer


def _eng(label, mode="live"):
    return SimpleNamespace(prof=SimpleNamespace(label=label), phase=SimpleNamespace(value="정규장"),
                           _is_market_hours=lambda: True, mode=mode, lane_info=None)


def _srv(shared, pennies):
    srv = object.__new__(UIServer)
    srv.engines = {"KR": _eng("국내"), "US": _eng("미국")}
    srv.paper, srv.cand = {}, {}
    srv.penny = SimpleNamespace(r=SimpleNamespace(_shared=shared), engines=pennies)
    srv._auth = lambda req: True
    return srv


async def test_penny_tabs_visible_while_starting():
    out = json.loads((await _srv(object(), {}).markets(None)).text)
    pen = [x for x in out if x.get("penny")]
    assert [x["market"] for x in pen] == ["KR_N", "US_N"]
    assert all(x["starting"] for x in pen) and [x["label"] for x in pen] == ["국내 동전주", "미국 동전주"]


async def test_penny_tab_ready_and_other_starting():
    kr = _eng("국내 동전주", mode="paper")
    out = json.loads((await _srv(object(), {"KR": kr}).markets(None)).text)
    pen = {x["market"]: x for x in out if x.get("penny")}
    assert pen["KR_N"]["starting"] is False and pen["US_N"]["starting"] is True


async def test_no_penny_tabs_without_toss_connection():
    out = json.loads((await _srv(None, {}).markets(None)).text)
    assert not [x for x in out if x.get("penny")]
