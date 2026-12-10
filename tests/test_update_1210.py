"""12-10 업데이트: 화면만 바뀐 버전은 다시 켜지 않고 적용 · 설치 파일 미리 받기 · 시작 점검 실패 시 되돌리기."""
import hashlib
import io
import json
import zipfile

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

import core.ui_patch as ui_patch
import core.updater as up


def _zip(files: dict) -> bytes:
    b = io.BytesIO()
    with zipfile.ZipFile(b, "w") as z:
        for k, v in files.items():
            z.writestr(k, v)
    return b.getvalue()


UI = {"index.html": "<html>new</html>", "app.js": "//new", "app.css": "/*new*/", "fonts/a.woff2": "x",
      "vendor/LICENSE-lightweight-charts": "MIT"}


@pytest.fixture
def data(tmp_path, monkeypatch):
    monkeypatch.setattr(up, "DATA_DIR", tmp_path)
    monkeypatch.setattr(ui_patch, "DATA_DIR", tmp_path)
    return tmp_path


def test_ui_patch_apply_active_cleanup(data):
    d = ui_patch.apply(_zip(UI), "1.1.121", "H1")
    assert (d / "app.js").read_text() == "//new" and (d / "fonts" / "a.woff2").is_file()
    assert ui_patch.active("H1", "1.1.120") == (d, "1.1.121")
    assert ui_patch.active("H2", "1.1.120") is None          # 매매 코드가 다르면 안 씀
    assert ui_patch.active("H1", "1.1.121") is None          # 설치본이 같거나 더 새 버전이면 안 씀
    ui_patch.cleanup("H2", "1.1.122")                         # 코드가 바뀐 버전을 설치한 뒤 → 지움
    assert not d.exists() and not ui_patch.state()


@pytest.mark.parametrize("bad", [{"../x.js": "x", **UI}, {"a.exe": "x", **UI}, {"app.js": "x"}])
def test_ui_patch_rejects_bad_zip(data, bad):
    with pytest.raises(ValueError):
        ui_patch.apply(_zip(bad), "1.1.121", "H1")
    assert not ui_patch.state()


def test_ui_only_detection(data):
    u = up.Updater()
    u.current = u.build = "1.1.120"
    u.code_hash = "H1"
    u.latest = {"version": "1.1.121", "code_hash": "H1", "ui_zip": "ui.zip", "ui_sha256": "s"}
    assert u.available and u.ui_only
    u.latest["code_hash"] = "H2"
    assert u.available and not u.ui_only
    u.code_hash = ""                                          # 지문 없는 예전 빌드 → 늘 전체 설치
    u.latest["code_hash"] = ""
    assert not u.ui_only


async def test_prefetch_then_install_skips_download(data, monkeypatch):
    payload = b"MZ" + b"y" * 4000
    calls = {"n": 0}

    def setup(r):
        calls["n"] += 1
        return web.Response(body=payload)
    man = {"version": "1.1.121", "setup": "DaytradeBot-Setup.exe", "sha256": hashlib.sha256(payload).hexdigest(),
           "size": len(payload)}
    app = web.Application()
    app.router.add_get("/version.json", lambda r: web.json_response(man))
    app.router.add_get("/DaytradeBot-Setup.exe", setup)
    srv = TestServer(app)
    await srv.start_server()
    try:
        monkeypatch.setattr(up.Updater, "installable", property(lambda self: True))
        u = up.Updater(base=str(srv.make_url("")).rstrip("/"))
        u.current = u.build = "1.1.120"
        await u.check()
        assert await u.prefetch() and u.status()["prefetched"]
        assert not await u.prefetch()                         # 같은 버전은 다시 받지 않음
        p = await u.download()                                # 누를 때: 받은 파일 그대로
        assert p.read_bytes() == payload and calls["n"] == 1
    finally:
        await srv.close()


def test_rollback_script_and_after_start(data, tmp_path):
    u = up.Updater()
    u.current = u.build = "1.1.120"
    d = up.upd_dir()
    d.mkdir(parents=True)
    prev = d / "DaytradeBot-Setup-1.1.120.exe"
    prev.write_bytes(b"MZ" + b"0" * 1_100_000)
    assert u.prev_setup() == prev
    bat = u.write_script(d / "DaytradeBot-Setup-1.1.121.exe", tmp_path / "DaytradeBot.exe", prev, "1.1.121")
    txt = bat.read_text(encoding="utf-8")
    assert "health-1.1.121.ok" in txt and "health-1.1.121.bad" in txt and str(prev) in txt and ":back" in txt
    assert 'IMAGENAME eq DaytradeBot.exe"' in txt
    txt = u.write_script(d / "s.exe", up.Path(r"C:\Apps\DaytradeBot\DaytradeBot.exe"), prev, "1.1.121").read_text(encoding="utf-8")
    assert 'taskkill /IM "DaytradeBot.exe"' in txt                   # 윈도 경로에서도 이름만
    # 되돌려진 뒤 예전 버전이 켜짐: 알림 + 그 버전은 다시 권하지 않음
    (d / "pending.json").write_text(json.dumps({"from": "1.1.120", "to": "1.1.121"}))
    u.mark_health("1.1.121", False, "KR 엔진 오류: TypeError")
    note = u.after_start()
    assert "되돌렸습니다" in note and "TypeError" in note and not u.pending()
    u.latest = {"version": "1.1.121"}
    assert not u.available
    u.latest = {"version": "1.1.122"}
    assert u.available


def test_no_rollback_script_without_prev(data, tmp_path):
    u = up.Updater()
    txt = u.write_script(tmp_path / "s.exe", tmp_path / "DaytradeBot.exe").read_text(encoding="utf-8")
    assert ":watch" not in txt


def test_prune_keeps_current_and_latest(data):
    u = up.Updater()
    u.current = u.build = "1.1.120"
    u.latest = {"version": "1.1.121"}
    d = up.upd_dir()
    d.mkdir(parents=True)
    for v in ("1.1.17", "1.1.119", "1.1.120", "1.1.121"):
        (d / f"DaytradeBot-Setup-{v}.exe").write_bytes(b"x")
        (d / f"DaytradeBot-Setup-{v}.log").write_bytes(b"x")
    (d / "run_update.bat").write_text("x")
    assert u.prune() == 4
    assert sorted(p.name for p in d.iterdir()) == ["DaytradeBot-Setup-1.1.120.exe", "DaytradeBot-Setup-1.1.120.log",
                                                   "DaytradeBot-Setup-1.1.121.exe", "DaytradeBot-Setup-1.1.121.log",
                                                   "run_update.bat"]


async def test_static_served_from_patch_dir(data):
    from ui import server as srv
    d = ui_patch.apply(_zip(UI), "1.1.121", "H1")
    old = srv.static_dir()
    app = web.Application()
    app.router.add_get("/static/{tail:.+}", srv._static)
    c = TestClient(TestServer(app))
    await c.start_server()
    try:
        r = await c.get("/static/app.js")
        assert await r.text() != "//new"                      # 기본은 설치본 화면
        srv.set_static_dir(d)
        r = await c.get("/static/app.js")
        assert await r.text() == "//new"
        r = await c.get("/static/..%2F..%2Fstate.json")
        assert r.status == 404
    finally:
        srv.set_static_dir(old)
        await c.close()


def test_code_hash_ignores_ui_and_tests(tmp_path):
    from tools.code_hash import code_hash
    (tmp_path / "a.py").write_text("x=1\n")
    (tmp_path / "ui" / "static").mkdir(parents=True)
    (tmp_path / "ui" / "static" / "app.js").write_text("1")
    paths = ["a.py", "ui/static/app.js"]
    h1 = code_hash(tmp_path, paths)
    (tmp_path / "ui" / "static" / "app.js").write_text("2")
    assert code_hash(tmp_path, paths) == h1                  # 화면만 바뀜 → 같은 지문
    (tmp_path / "a.py").write_bytes(b"x=1\r\n")
    assert code_hash(tmp_path, paths) == h1                  # 줄바꿈 차이는 무시
    (tmp_path / "a.py").write_text("x=2\n")
    assert code_hash(tmp_path, paths) != h1


def test_resume_flag_survives_double_start(monkeypatch):
    """12-10: 설치가 두 번 돌아 프로그램이 두 번 켜지자 두 번째는 정지 상태로 켜졌다 → 10분 동안은 계속 이어감."""
    import engine as eng
    t = {"now": 1000.0}
    monkeypatch.setattr(eng.time, "time", lambda: t["now"])
    v = eng.resume_mark(True)
    assert eng.resume_ok(v)
    t["now"] += 95
    assert eng.resume_ok(v)                                   # 두 번째 시작도 이어감
    t["now"] += 600
    assert not eng.resume_ok(v)                               # 오래된 표시는 무시
    assert not eng.resume_ok(eng.resume_mark(False))
    assert eng.resume_ok(True) and not eng.resume_ok(False)   # 예전 형식


def test_batch_verifies_install_and_runs_once(data, tmp_path):
    """12-10 밤: 성공한 설치 뒤 한 번 더 설치가 돌아 _internal 을 지우다 멈춰 설치가 반쯤 지워졌다 (웹뷰 파일 없음 → 안 켜짐)."""
    u = up.Updater()
    u.current = u.build = "1.1.126"
    d = up.upd_dir()
    d.mkdir(parents=True)
    prev = d / "DaytradeBot-Setup-1.1.126.exe"
    txt = u.write_script(d / "DaytradeBot-Setup-1.1.127.exe", up.Path(r"C:\A\DaytradeBot.exe"), prev, "1.1.127").read_text(
        encoding="utf-8")
    assert "install.lock" in txt and "|| exit /b 0" in txt                     # 배치 두 번 실행 방지
    assert 'findstr /C:"1.1.127"' in txt and "win-arm64" in txt and "ui\\static\\app.js" in txt
    assert "if errorlevel 1 (\r\n  ping -n 6" not in txt                       # 종료 코드만 보고 다시 설치하지 않음
    assert txt.index(":installed") > txt.index("Setup-1.1.126.restore.log")      # 두 번 다 덜 되면 지금 버전으로
    assert txt.count("goto installed") == 2


async def test_update_double_click_is_blocked_before_network(monkeypatch):
    import asyncio
    import main as m
    r = m.Runner.__new__(m.Runner)
    gate = asyncio.Event()

    class U:
        def status(self):
            return {}
    r.updater = U()

    async def slow(u, now, force):
        await gate.wait()
        return {"ok": True, "msg": "first"}
    r._handle_update_apply = slow
    t1 = asyncio.create_task(r.handle_update(True))
    await asyncio.sleep(0)
    second = await r.handle_update(True)
    assert "진행 중" in second["msg"]
    gate.set()
    assert (await t1)["msg"] == "first"


def test_start_crash_marks_new_version_bad(data, monkeypatch):
    import main as m
    d = up.upd_dir()
    d.mkdir(parents=True)
    (d / "pending.json").write_text(json.dumps({"from": "1.1.122", "to": "1.1.126"}))
    monkeypatch.setattr(up, "build_info", lambda: {})                           # 설치가 덜 돼 버전 파일 없음 → dev
    m._mark_start_failed(RuntimeError("Cannot find win-arm64"))
    assert "win-arm64" in up.health_file("1.1.126", False).read_text(encoding="utf-8")


async def test_engine_remembers_last_user_start(settings):
    """12-10 밤: 깨진 업데이트를 손으로 다시 설치하니 '정지'로 켜졌다 → 마지막으로 누른 시작/정지를 기억."""
    from engine import Engine
    settings.mode = "demo"
    e = Engine(settings)
    try:
        assert e.risk.manual_pause                         # 처음엔 정지
        await e.command("resume")
        assert e.db.kv_get("user_run:KR", False, shared=True) is True
    finally:
        e.db.close()
    e2 = Engine(settings)
    try:
        assert not e2.risk.manual_pause                    # 다시 켜도 실행 상태
        await e2.command("halt")
        assert e2.db.kv_get("user_run:KR", True, shared=True) is False
    finally:
        e2.db.close()
    e3 = Engine(settings)
    try:
        assert e3.risk.manual_pause                        # 정지를 눌렀으면 정지로
    finally:
        e3.db.close()
