"""설치본(exe)에 우리 코드가 빠지지 않게 (12-25, tools/bundle_check.py · tools/smoke_exe.py).

12-25: 배포된 exe 를 열어 보니 core/cleanup.py 가 들어 있지 않았다. main.py 가 `__import__("core.cleanup")` 로 불러서
빌드 도구가 이 파일이 쓰이는 줄 몰랐고, 설치본에서는 '찌꺼기 정리'가 12-11 부터 한 번도 돌지 않았다 (오류는 DEBUG 로만 남음).
워크플로의 `--collect-submodules intel/backtest` 도 `pyinstaller` 명령으로는 아무 일도 하지 않고 있었다."""
import importlib.util
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _load(name):
    spec = importlib.util.spec_from_file_location(name, ROOT / "tools" / f"{name}.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


bc = _load("bundle_check")
smoke = _load("smoke_exe")
WF = (ROOT / ".github" / "workflows" / "release.yml").read_text(encoding="utf-8")


def test_app_modules_cover_app_code_only():
    mods = bc.app_modules()
    for m in ("core.cleanup", "core.show_signal", "core.backup", "engine", "ui.server", "intel", "backtest.toss_dataset"):
        assert m in mods
    assert "main" not in mods                               # 시작 스크립트는 모듈 목록에 이름으로 안 들어간다
    assert not [m for m in mods if m.split(".")[0] in ("tests", "tools", "research")]


def test_no_dynamic_import_of_our_modules():
    """글자로 부르는 import 는 빌드 도구가 못 본다 → 앱 코드에서는 쓰지 않는다."""
    assert bc.dynamic_imports() == []


def test_dynamic_import_detector_catches_the_old_bug(tmp_path):
    (tmp_path / "core").mkdir()
    (tmp_path / "core" / "__init__.py").write_text("", encoding="utf-8")
    (tmp_path / "core" / "cleanup.py").write_text("def run():\n    return 1\n", encoding="utf-8")
    (tmp_path / "main.py").write_text(
        'import importlib\n'
        'def a():\n    return __import__("core.cleanup", fromlist=["run"]).run()\n'
        'def b():\n    return importlib.import_module("core.cleanup")\n'
        'def c(name):\n    return importlib.import_module(name)\n'          # 이름이 변수면 알 수 없다 (잡지 않음)
        'def d():\n    return __import__("json")\n', encoding="utf-8")       # 우리 것이 아니면 상관없다
    got = bc.dynamic_imports(tmp_path)
    assert got == ["main.py:3 core.cleanup", "main.py:5 core.cleanup"]


def test_workflow_collects_every_package():
    """새 패키지 폴더를 만들면 워크플로의 두 빌드 명령 모두에 --collect-submodules 로 넣어야 한다."""
    have = bc.collected_packages(WF)
    assert set(bc.app_packages()) <= have, sorted(set(bc.app_packages()) - have)
    assert {"webview", "pystray"} <= have


def test_workflow_calls_pyinstaller_as_module():
    assert bc.uses_module_runner(WF)
    assert not bc.uses_module_runner("      run: |\n          pyinstaller --noconfirm main.py\n")
    assert bc.collected_packages("  pyinstaller --collect-submodules a `\n    --collect-submodules b `\n    main.py\n"
                                 "\n  pyinstaller --collect-submodules a main.py\n") == {"a"}


def test_workflow_checks_bundle_before_publishing():
    i_build, i_check, i_pub = WF.index("Build (folder"), WF.index("tools/bundle_check.py dist\\DaytradeBot"), WF.index("Publish latest build")
    assert i_build < i_check < i_pub
    assert "tools/bundle_check.py dist1\\DaytradeBot.exe" in WF


def test_bundle_reader_is_graceful_on_bad_file(tmp_path):
    f = tmp_path / "not_an_exe.bin"
    f.write_bytes(b"hello")
    assert bc.bundled_modules(f) is None
    assert bc.missing_modules(f) is None
    assert bc.main([str(f)]) == 0                           # 검사 도구 탓에 배포가 막히지 않게


def test_missing_static_lists_absent_ui_files(tmp_path):
    src = ROOT / "ui" / "static"
    for p in src.rglob("*"):
        if p.is_file() and p.name != "app.js":
            d = tmp_path / p.relative_to(src)
            d.parent.mkdir(parents=True, exist_ok=True)
            d.write_bytes(b"x")
    assert bc.missing_static(tmp_path) == ["app.js"]
    (tmp_path / "app.js").write_bytes(b"x")
    assert bc.missing_static(tmp_path) == []


# ---------------------------------------------------------------- 빌드한 exe 켜 보기 (판정만 여기서 확인)
def test_smoke_judge_passes_clean_run():
    assert smoke.judge(True, True, "INFO ui: UI: http://127.0.0.1:8791/?t=***\n", "--- 시작 ---\n") == []
    assert smoke.judge(True, True, "INFO engine: 엔진 시작 · 모드 demo\n", "", engines=True) == []


def test_smoke_judge_flags_build_problems():
    assert smoke.judge(False, True, "", "")[0].startswith("프로세스")
    assert smoke.judge(True, False, "", "")[0].startswith("화면 서버")
    r = smoke.judge(True, True, "WARNING main: 찌꺼기 정리 실패\nModuleNotFoundError: No module named 'core.cleanup'\n", "")
    assert len(r) == 1 and "core.cleanup" in r[0]
    assert smoke.judge(True, True, "WARNING selfcheck: 설치 점검: 화면 파일이 없습니다: app.js\n", "")
    assert smoke.judge(True, True, "", "Traceback (most recent call last):\n  ...\n")
    assert smoke.judge(True, True, "ERROR root: 엔진 오류로 종료\n", "")
    assert smoke.judge(True, True, "INFO ui: UI\n", "", engines=True) == ["데모 엔진이 켜졌다는 기록이 없습니다"]


def test_smoke_judge_ignores_network_noise():
    """CI 에서는 시세 서버에 못 닿는다: 그런 경고는 빌드 문제가 아니다."""
    log = ("WARNING coin: 코인 시세: TimeoutError\nWARNING main: 새 버전 확인 실패\n"
           "Traceback (most recent call last):\n  aiohttp.ClientConnectorError: Cannot connect\n")
    assert smoke.judge(True, True, log, "") == []


def test_tools_survive_a_non_utf8_console():
    """Windows CI 의 표준 출력은 cp1252 일 수 있다. 한글 안내를 찍다가 검사 도구가 죽으면 빌드가 엉뚱하게 실패한다."""
    import subprocess
    import sys
    env = {**__import__("os").environ, "PYTHONIOENCODING": "cp1252", "PYTHONUTF8": "0"}
    for tool, arg in (("bundle_check.py", str(ROOT / "README.md")), ("smoke_exe.py", "")):
        cmd = [sys.executable, str(ROOT / "tools" / tool)] + ([arg] if arg else [])
        r = subprocess.run(cmd, env=env, capture_output=True, timeout=120)
        assert b"UnicodeEncodeError" not in r.stderr, r.stderr[-400:]
        assert r.returncode in (0, 2), (tool, r.returncode, r.stderr[-400:])


# ---------------------------------------------------------------- 설치된 예전 버전의 업데이트 확인 조건
def _fake_dist(tmp_path, version="1.1.200", skip=()):
    from core.updater import INSTALL_CHECK_FILES, INSTALL_MANIFEST
    d = tmp_path / "DaytradeBot"
    for f in INSTALL_CHECK_FILES:
        if f in skip:
            continue
        p = d.joinpath(*f.split("\\"))
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b"x")
    if INSTALL_MANIFEST not in skip:
        d.mkdir(parents=True, exist_ok=True)
        (d / INSTALL_MANIFEST).write_text('\ufeff{"version":"%s","files":[]}' % version, encoding="utf-8")
    return d


def test_update_check_files_present(tmp_path):
    d = _fake_dist(tmp_path)
    assert bc.missing_install_files(d, "1.1.200") == []
    assert bc.missing_install_files(d) == []


def test_update_check_catches_moved_library_file(tmp_path):
    """라이브러리가 파일 위치를 바꾸면(예: WebView2Loader.dll) 설치된 PC 의 업데이트가 모두 되돌아간다 → 빌드에서 막는다."""
    from core.updater import INSTALL_CHECK_FILES
    d = _fake_dist(tmp_path, skip=(INSTALL_CHECK_FILES[1],))
    assert bc.missing_install_files(d, "1.1.200") == [INSTALL_CHECK_FILES[1]]


def test_update_check_catches_wrong_or_missing_manifest(tmp_path):
    from core.updater import INSTALL_MANIFEST
    d = _fake_dist(tmp_path, version="1.1.199")
    assert bc.missing_install_files(d, "1.1.200") == [f"{INSTALL_MANIFEST} 에 버전 1.1.200 이 적혀 있지 않음"]
    d2 = _fake_dist(tmp_path / "b", skip=(INSTALL_MANIFEST,))
    assert bc.missing_install_files(d2, "1.1.200") == [INSTALL_MANIFEST]


def test_update_check_matches_what_the_batch_checks(tmp_path):
    """배치 파일이 확인하는 경로와 빌드 검사가 보는 경로가 같은 상수에서 나온다 (따로 놀지 않게)."""
    from pathlib import PureWindowsPath
    from core import updater as u
    up = u.Updater()
    bat = up.write_script(tmp_path / "DaytradeBot-Setup-1.1.200.exe", PureWindowsPath(r"C:\P\DaytradeBot\DaytradeBot.exe"),
                          tmp_path / "DaytradeBot-Setup-1.1.199.exe", "1.1.200")
    txt = bat.read_bytes().decode("utf-8")
    for f in u.INSTALL_CHECK_FILES:
        assert f'if exist "C:\\P\\DaytradeBot\\{f}"' in txt
    assert f'findstr /C:"1.1.200" "C:\\P\\DaytradeBot\\{u.INSTALL_MANIFEST}"' in txt
    # 12-10 부터 설치돼 있는 버전들이 확인하는 경로: 빼거나 바꾸면 안 된다
    assert "_internal\\ui\\static\\app.js" in u.INSTALL_CHECK_FILES
    assert "_internal\\webview\\lib\\runtimes\\win-arm64\\native\\WebView2Loader.dll" in u.INSTALL_CHECK_FILES


def test_workflow_checks_update_conditions_and_caps_builder():
    assert "--dist dist\\DaytradeBot --version ${{ steps.ver.outputs.version }}" in WF
    assert '"pyinstaller>=6.10,<7"' in WF
    req = (ROOT / "requirements.txt").read_text(encoding="utf-8")
    for name in ("aiohttp", "cryptography", "pywebview", "pystray", "Pillow"):
        line = next(ln for ln in req.splitlines() if ln.startswith(name))
        assert ",<" in line.split(";")[0], line               # 큰 버전을 묶어 둔다


# ---------------------------------------------------------------- 켜 보기 도구: 사본에서 켜기 · 한 번 더 실행 판정
def test_smoke_runs_from_a_copy_not_the_build_folder(tmp_path):
    src = tmp_path / "dist" / "DaytradeBot"
    (src / "_internal" / "ui").mkdir(parents=True)
    (src / "_internal" / "ui" / "x.txt").write_text("1", encoding="utf-8")
    exe = src / "DaytradeBot.exe"
    exe.write_bytes(b"MZ")
    out = smoke.stage_copy(exe, tmp_path / "run")
    assert out == tmp_path / "run" / "app" / "DaytradeBot.exe" and out.is_file()
    assert (out.parent / "_internal" / "ui" / "x.txt").is_file()
    (out.parent / "_internal" / "made_while_running.pyc").write_bytes(b"x")     # 켜는 동안 생긴 파일
    assert sorted(p.name for p in (src / "_internal").iterdir()) == ["ui"]      # 배포 폴더에는 섞이지 않는다
    one = tmp_path / "dist1" / "DaytradeBot.exe"
    one.parent.mkdir()
    one.write_bytes(b"MZ")
    assert smoke.stage_copy(one, tmp_path / "run1").read_bytes() == b"MZ"


def test_smoke_judge_again():
    ok_log = "INFO main: 한 번 더 실행되어 창을 앞으로 가져왔습니다\n"
    assert smoke.judge_again(True, 0, 0.8, ok_log) == []
    assert smoke.judge_again(True, 0, 0.8, "INFO main: 한 번 더 실행되어 트레이에서 창을 다시 열었습니다\n", tray=True, trayed=True) == []
    assert any("끝나지 않았습니다" in x for x in smoke.judge_again(True, None, 25.0, ok_log))
    assert any("기록이 없습니다" in x for x in smoke.judge_again(True, 0, 14.5, ""))
    assert any("꺼졌습니다" in x for x in smoke.judge_again(False, 0, 1.0, ok_log))
    assert any("트레이로 숨었다는" in x for x in smoke.judge_again(True, 0, 1.0, ok_log, tray=True, trayed=False))
    assert any("가져오지 못함" in x for x in smoke.judge_again(True, 0, 1.0, ok_log + "WARNING main: 창을 앞으로 가져오지 못함 (같은 실패는…)\n"))


def test_smoke_expects_periodic_jobs_when_run_long_enough():
    ok = "INFO engine: 엔진 시작 · 모드 demo\nINFO main: 프로그램 상태: 메모리 98MB · 스레드 9개 · 작업 38개\n"
    assert smoke.judge(True, True, ok, "", engines=True, jobs=True) == []
    assert smoke.judge(True, True, "INFO engine: 엔진 시작 · 모드 demo\n", "", engines=True, jobs=True) == \
        ["'프로그램 상태' 줄이 없습니다 (주기 작업이 돌지 않음)"]
    assert smoke.judge(True, True, "INFO engine: 엔진 시작 · 모드 demo\n", "", engines=True, jobs=False) == []
    bad = smoke.judge(True, True, ok + "WARNING main: 찌꺼기 정리 실패 (같은 실패는 하루에 한 번만 경고로 남김)\n", "", engines=True, jobs=True)
    assert len(bad) == 1 and "찌꺼기 정리 실패" in bad[0]
    assert smoke.judge(True, True, ok + "ERROR tasks: 뒤에서 돌던 작업이 오류로 끝났습니다 (Engine._exit)\n", "", engines=True, jobs=True)
