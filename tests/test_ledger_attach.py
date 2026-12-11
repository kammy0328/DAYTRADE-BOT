"""12-11: 주문 내역 작업이 엔진보다 먼저 떠서 차트에 '내 매수·매도'가 안 보였다 → 계산할 때마다 엔진에 붙인다."""
import asyncio
from types import SimpleNamespace

import main
from broker.toss_client import TossClient


def test_refresh_attaches_ledger_to_engines(tmp_path, monkeypatch):
    monkeypatch.setattr(main, "DATA_DIR", tmp_path)

    class Md(TossClient):
        def __init__(self):
            pass

        async def _request(self, *a, params=None, **k):
            return {"orders": [], "hasNext": False}
    db = SimpleNamespace(_query=lambda *a, **k: [])
    e = SimpleNamespace(mode="live", md=Md(), db=db, scanner=SimpleNamespace(name=lambda s: s), toss_month=None,
                        bot_oids=lambda: (set(), set()))
    r = SimpleNamespace(engines={"KR": e}, penny=None)
    for n in ("ledger_refresh", "_ledger_attach", "ledger_refresh"):
        setattr(r, n, getattr(main.Runner, n).__get__(r))
    asyncio.run(r.ledger_refresh())
    assert getattr(e, "ledger", None) is r._ledger and callable(e.ledger_kick)
