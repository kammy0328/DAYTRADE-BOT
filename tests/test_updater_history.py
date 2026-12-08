"""앱 안 업데이트, 재시작 후 화면 복원(활동 기록·최근 거래·마지막 감시 종목)."""
import hashlib

from datetime import datetime, timedelta

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

import core.updater as up


async def _server(payload: bytes, manifest: dict):
    app = web.Application()
    app.router.add_get("/version.json", lambda r: web.json_response(manifest))
    app.router.add_get("/DaytradeBot-Setup.exe", lambda r: web.Response(body=payload))
    srv = TestServer(app)
    await srv.start_server()
    return srv


async def test_update_check_download_and_verify(tmp_path, monkeypatch):
    monkeypatch.setattr(up, "DATA_DIR", tmp_path)
    payload = b"MZ" + b"x" * 5000
    good = {"version": "1.1.9", "setup": "DaytradeBot-Setup.exe", "sha256": hashlib.sha256(payload).hexdigest(),
            "size": len(payload)}
    srv = await _server(payload, good)
    try:
        u = up.Updater(base=str(srv.make_url("")).rstrip("/"))
        u.current = "1.1.3"
        st = await u.check()
        assert st["available"] and st["latest"] == "1.1.9"
        p = await u.download()
        assert p.read_bytes() == payload and u.state == "ready"
        u.current = "1.1.10"
        assert not u.available                              # 숫자 비교 (문자열 비교면 1.1.10 < 1.1.9 로 오판)
    finally:
        await srv.close()


async def test_update_rejects_tampered_file(tmp_path, monkeypatch):
    monkeypatch.setattr(up, "DATA_DIR", tmp_path)
    bad = {"version": "1.1.9", "setup": "DaytradeBot-Setup.exe", "sha256": "0" * 64, "size": 10}
    srv = await _server(b"evil", bad)
    try:
        u = up.Updater(base=str(srv.make_url("")).rstrip("/"))
        u.current = "1.1.3"
        await u.check()
        with pytest.raises(RuntimeError):
            await u.download()
        assert not list((tmp_path / "update").glob("*.exe"))
    finally:
        await srv.close()


async def test_update_uses_commit_pinned_files(tmp_path, monkeypatch):
    """브랜치 주소(캐시로 예전 파일)가 아니라 지금 커밋 주소에서 version.json 과 설치 파일을 받는다."""
    monkeypatch.setattr(up, "DATA_DIR", tmp_path)
    sha = "a" * 40
    new, old = b"MZ" + b"n" * 3000, b"MZ" + b"o" * 3000
    app = web.Application()
    app.router.add_get("/api/commits/builds", lambda r: web.Response(text=sha))
    app.router.add_get(f"/raw/{sha}/version.json", lambda r: web.json_response(
        {"version": "1.1.9", "setup": "DaytradeBot-Setup.exe", "sha256": hashlib.sha256(new).hexdigest(), "size": len(new)}))
    app.router.add_get(f"/raw/{sha}/DaytradeBot-Setup.exe", lambda r: web.Response(body=new))
    app.router.add_get("/stale/version.json", lambda r: web.json_response({"version": "1.1.3"}))
    app.router.add_get("/stale/DaytradeBot-Setup.exe", lambda r: web.Response(body=old))
    srv = TestServer(app)
    await srv.start_server()
    try:
        root = str(srv.make_url("")).rstrip("/")
        u = up.Updater(base=root + "/stale", api=root + "/api/commits/builds", raw=root + "/raw")
        u.current = "1.1.3"
        st = await u.check()
        assert st["available"] and st["latest"] == "1.1.9" and u.commit == sha
        assert (await u.download()).read_bytes() == new
        u2 = up.Updater(base=root + "/stale", api=root + "/nope", raw=root + "/raw")   # API 실패 → 브랜치 주소로
        u2.current = "1.1.3"
        assert not (await u2.check())["available"]
    finally:
        await srv.close()


def test_dev_build_never_offers_update():
    u = up.Updater()
    u.current, u.latest = "dev", {"version": "9.9.9"}
    assert not u.available


def test_history_queries(tmp_path):
    from core.models import ExitReason, Trade
    from storage.logger_db import LoggerDB
    db = LoggerDB(tmp_path / "t.sqlite3", "paper")
    t0 = datetime(2026, 12, 4, 23, 40)
    for i, net in enumerate((1200.0, -500.0, 800.0)):
        db.insert_trade(Trade("NVDA", "엔비디아", t0 + timedelta(days=i // 2), t0 + timedelta(days=i // 2, minutes=5),
                              1, 100, 101, net + 10, 10, net, ExitReason.TAKE_PROFIT))
    db.log_event(t0, "info", "engine", "지난 기록")
    days = db.daily_summary(10)
    assert [d["trades"] for d in days] == [1, 2] and days[1]["net"] == pytest.approx(700.0)
    assert len(db.recent_trades(20)) == 3
    assert db.recent_logs(10)[-1]["msg"] == "지난 기록"
    db.kv_set("user_halt", True, shared=True)
    assert LoggerDB(tmp_path / "t.sqlite3", "live").kv_get("user_halt", False, shared=True) is True


def test_engine_restores_logs_and_last_watch(settings):
    from engine import Engine
    settings.mode = "demo"
    e = Engine(settings)
    e.log("info", "재시작 전 기록")
    e.db.kv_set("last_watch", {"at": "2026-12-07T15:20:00+09:00",
                               "items": [{"symbol": "005930", "name": "삼성전자", "price": 70000, "change": 0.01,
                                          "amount": 1e11, "rank": 1, "score": 1, "rvol": 2.0, "vwap": 69000,
                                          "blocked": "", "held": False}]})
    e.db.close()
    e2 = Engine(settings)
    assert any(x["msg"] == "재시작 전 기록" for x in e2.events.log_history)
    snap = e2.snapshot()
    if snap["phase"] not in ("TRADING", "OPENING", "NO_NEW_ENTRY"):
        assert snap["watch_at"] and snap["watch"][0]["stale"]
    assert "history" in snap
    e2.db.close()


def test_update_script_installs_silently_then_relaunches(tmp_path):
    from pathlib import Path
    setup = tmp_path / "DaytradeBot-Setup-1.1.18.exe"
    setup.write_bytes(b"MZ")
    bat = up.Updater().write_script(setup, Path(r"C:\Apps\DaytradeBot\DaytradeBot.exe"))
    lines = bat.read_text(encoding="utf-8").splitlines()
    i_setup = next(i for i, l in enumerate(lines) if "/VERYSILENT" in l)
    i_start = next(i for i, l in enumerate(lines) if l.startswith('start ""'))
    assert i_setup < i_start and '"' + str(setup) + '"' in lines[i_setup]
    assert "\\\\" not in lines[i_setup]          # 따옴표를 이스케이프하지 않음 (cmd 해석 오류 원인)


def test_update_script_waits_for_app_to_exit_before_installing(tmp_path):
    import os
    from pathlib import Path
    setup = tmp_path / "DaytradeBot-Setup.exe"
    setup.write_bytes(b"MZ")
    lines = up.Updater().write_script(setup, Path(r"C:\Apps\DaytradeBot\DaytradeBot.exe")).read_text(encoding="utf-8").splitlines()
    i_wait = next(i for i, l in enumerate(lines) if f"PID eq {os.getpid()}" in l)
    i_setup = next(i for i, l in enumerate(lines) if "/VERYSILENT" in l)
    assert i_wait < i_setup                       # 프로그램이 꺼진 걸 확인한 뒤에 설치 (_internal 이 덜 깔리던 문제)
