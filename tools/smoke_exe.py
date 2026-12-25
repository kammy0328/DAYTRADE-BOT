"""빌드한 exe 를 데모 모드로 잠깐 켜 보고, 켜지자마자 죽거나 빠진 파일이 없는지 본다 (CI, Windows).

지금까지는 빌드한 exe 를 한 번도 켜 보지 않고 배포했다. 자동 업데이트(12-25)가 생겨 사람이 보지 않는 사이에 설치되므로,
'켜지지도 않는 빌드'는 배포 전에 걸러 낸다. (켜진 뒤의 문제는 앱의 시작 점검과 되돌리기가 맡는다)

보는 것
- 프로세스가 run_s 초 동안 살아 있는가
- 화면 서버가 응답하는가 (토큰 없이 부르면 403: 떠 있다는 뜻)
- 기록(bot.log·crash.log)에 모듈을 못 찾는 오류(ModuleNotFoundError·ImportError)나 설치 점검 경고가 없는가

설정·기록은 임시 폴더에 쓴다 (LOCALAPPDATA 를 바꿔서). 데모 모드라 주문·토스 로그인은 일어나지 않는다.
Windows 에서는 빈 키 보관함을 미리 만들어 시작 화면을 지나 데모 엔진까지 켜지게 한다 (엔진이 켜졌다는 기록도 확인).
그 밖의 환경에서는 시작 화면까지만 본다.

쓰는 법: python tools/smoke_exe.py dist\\DaytradeBot\\DaytradeBot.exe [초]
"""
from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

PORT = 8791
BAD_WORDS = ("ModuleNotFoundError", "ImportError", "설치 점검:", "No module named")


def server_up(port: int = PORT, timeout: float = 2.0) -> bool:
    try:
        urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=timeout)
        return True
    except urllib.error.HTTPError as e:
        return e.code in (200, 403)                 # 403 = 토큰 없이 불러서 거절 (서버는 떠 있음)
    except Exception:  # noqa: BLE001
        return False


def scan(text: str) -> list[str]:
    """기록에서 '빌드가 잘못됐다'는 뜻의 줄만 고른다 (네트워크 오류 같은 CI 환경 탓은 보지 않는다)."""
    return [ln.strip()[:300] for ln in text.splitlines() if any(w in ln for w in BAD_WORDS)]


def read(p: Path) -> str:
    try:
        return p.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def prepare_keys(data: Path) -> bool:
    """빈 키 보관함을 만들어 둔다 (데모는 키가 필요 없지만, 보관함이 없으면 '처음 설정' 화면에서 기다린다). 만들었으면 True."""
    try:
        sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
        from core.keystore import KeyStore
        if not KeyStore.available():
            return False
        data.mkdir(parents=True, exist_ok=True)
        KeyStore(data).save({}, replace=True)
        return KeyStore(data).exists()
    except Exception as e:  # noqa: BLE001
        print(f"[smoke] 키 보관함 준비 실패 ({type(e).__name__}: {e}) → 시작 화면까지만 확인")
        return False


ENGINE_UP = "엔진 시작"
ENGINE_DEAD = ("엔진 오류로 종료", "시작 점검 실패")


def judge(alive: bool, up: bool, bot_log: str, crash_log: str, engines: bool = False) -> list[str]:
    """문제 목록 (빈 목록이면 통과). engines: 데모 엔진까지 켜지는 것을 기대하는가."""
    out = []
    if not up:
        out.append("화면 서버가 뜨지 않았습니다")
    if not alive:
        out.append("프로세스가 도중에 꺼졌습니다")
    if engines and up and ENGINE_UP not in bot_log:
        out.append("데모 엔진이 켜졌다는 기록이 없습니다")
    bad = scan(bot_log) + scan(crash_log)
    bad += [ln.strip()[:300] for ln in bot_log.splitlines() if any(w in ln for w in ENGINE_DEAD)]
    if "Traceback" in crash_log:
        bad.append("crash.log 에 오류 기록(Traceback)")
    if bad:
        out.append("기록에 빌드 문제: " + " | ".join(bad[:5]))
    return out


def _utf8_out() -> None:
    """Windows CI 의 표준 출력은 한글을 못 쓰는 인코딩(cp1252)일 수 있다: 한글을 찍다가 도구가 죽지 않게 UTF-8 로 바꾼다."""
    for st in (sys.stdout, sys.stderr):
        try:
            st.reconfigure(encoding="utf-8", errors="replace")
        except Exception:  # noqa: BLE001
            pass


def main(argv: list[str]) -> int:
    _utf8_out()
    if not argv:
        print(__doc__)
        return 2
    exe = str(Path(argv[0]).resolve())
    run_s = float(argv[1]) if len(argv) > 1 else 45.0
    base = Path(tempfile.mkdtemp(prefix="dtb_smoke_"))
    env = dict(os.environ, LOCALAPPDATA=str(base))
    data = base / "DaytradeBot" / "data"
    engines = prepare_keys(data)
    print(f"[smoke] {exe} --mode demo --headless --port {PORT} (기록: {data}, 데모 엔진까지: {'예' if engines else '아니오'})")
    p = subprocess.Popen([exe, "--mode", "demo", "--headless", "--port", str(PORT)], env=env, cwd=str(base))
    up = False
    t0 = time.time()
    try:
        while time.time() - t0 < 120 and p.poll() is None:
            if server_up():
                up = True
                break
            time.sleep(1)
        print(f"[smoke] 화면 서버 {'응답' if up else '응답 없음'} ({time.time() - t0:.0f}초)")
        t1 = time.time()
        while up and time.time() - t1 < run_s and p.poll() is None:
            time.sleep(1)
        alive = p.poll() is None
    finally:
        if p.poll() is None:
            p.kill()
            try:
                p.wait(10)
            except Exception:  # noqa: BLE001
                pass
    bot_log, crash_log = read(data / "bot.log"), read(data / "crash.log")
    issues = judge(alive, up, bot_log, crash_log, engines)
    print(f"[smoke] bot.log {len(bot_log.splitlines())}줄, crash.log {len(crash_log.splitlines())}줄")
    for ln in bot_log.splitlines()[-25:]:
        print("   | " + ln[:220])
    if issues:
        for i in issues:
            print("[smoke] 실패: " + i)
        return 1
    print("[smoke] 통과")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
