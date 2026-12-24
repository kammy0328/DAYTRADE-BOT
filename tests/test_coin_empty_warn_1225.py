"""코인 시세·선물 감시가 끊겼을 때 경고에 원인이 비어 '코인 시세: ' 로만 남던 문제 (12-15~12-25 매일 점검에서 반복 확인).

asyncio.TimeoutError(), aiohttp.ServerDisconnectedError() 처럼 str(e) 가 빈 예외는 내용 없이 찍혀
무엇 때문에 끊겼는지 알 수 없었다. 빈 내용이면 예외 종류 이름을 남긴다.
"""
import asyncio
import logging

import pytest

from coin.kimp import KimpMonitor
from coin.positioning import PositioningPaper


async def _run_once(mon, attr, monkeypatch):
    async def boom(*_a, **_k):
        raise asyncio.TimeoutError()

    async def noop(*_a, **_k):
        return None

    monkeypatch.setattr(mon, "bootstrap", noop)
    monkeypatch.setattr(mon, attr, boom)
    if hasattr(mon, "fetch_funding"):
        monkeypatch.setattr(mon, "fetch_funding", noop)

    real_sleep = asyncio.sleep

    async def short_sleep(_s):
        raise asyncio.CancelledError()       # 첫 대기에서 멈춘다 (경고는 이미 찍힘)

    monkeypatch.setattr(asyncio, "sleep", short_sleep)
    try:
        with pytest.raises(asyncio.CancelledError):
            await mon.run()
    finally:
        monkeypatch.setattr(asyncio, "sleep", real_sleep)


def test_kimp_warning_names_exception_when_message_empty(tmp_path, monkeypatch, caplog):
    mon = KimpMonitor(tmp_path)
    with caplog.at_level(logging.WARNING, logger="coin"):
        asyncio.run(_run_once(mon, "fetch_quote", monkeypatch))
    msgs = [r.getMessage() for r in caplog.records if "코인 시세" in r.getMessage()]
    assert msgs and all("TimeoutError" in m for m in msgs), msgs
    assert "TimeoutError" in mon.error


def test_positioning_warning_names_exception_when_message_empty(tmp_path, monkeypatch, caplog):
    mon = PositioningPaper(tmp_path)
    with caplog.at_level(logging.WARNING, logger="coin"):
        asyncio.run(_run_once(mon, "fetch_price", monkeypatch))
    msgs = [r.getMessage() for r in caplog.records if "코인 선물" in r.getMessage()]
    assert msgs and all("TimeoutError" in m for m in msgs), msgs
    assert "TimeoutError" in mon.error
