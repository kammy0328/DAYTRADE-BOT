"""장중 실제 보유가 있으면 업데이트를 보유 정리·장 마감 뒤로 미룬다."""
import asyncio
from types import SimpleNamespace

import main


class Upd:
    available, installable, current, error = True, True, "1.1.44", ""
    latest = {"version": "1.1.45"}

    def __init__(self):
        self.launched = 0

    async def check(self):
        return None

    def status(self):
        return {"available": True}

    async def download(self):
        return "setup.exe"

    def launch(self, setup):
        self.launched += 1


def runner(pos, hours=True, mode="live"):
    r = main.Runner.__new__(main.Runner)
    r.updater = Upd()
    eng = SimpleNamespace(mode=mode, pf=SimpleNamespace(positions=pos), _is_market_hours=lambda: hours,
                          risk=SimpleNamespace(manual_pause=False), db=SimpleNamespace(kv_set=lambda *a, **k: None),
                          _persist_state=lambda: None)
    r.engines = {"KR": eng}
    r.settings = SimpleNamespace(mode=mode)
    r._close_for_update = lambda: None
    return r


def test_defers_while_holding_live_in_market():
    r = runner({"005930": 1})
    out = asyncio.run(r.handle_update(True))
    assert out["pending"] and r.updater.launched == 0 and r._upd_pending
    assert asyncio.run(r.handle_update(False))["pending"]


def test_installs_now_when_forced_flat_or_closed():
    async def go(r, **k):
        out = await r.handle_update(True, **k)
        await asyncio.sleep(0)
        return out
    r = runner({"005930": 1})
    assert asyncio.run(go(r, now=True))["ok"] and r.updater.launched == 1
    for r in (runner({}), runner({"005930": 1}, hours=False), runner({"005930": 1}, mode="paper")):
        assert asyncio.run(go(r))["ok"] and r.updater.launched == 1
