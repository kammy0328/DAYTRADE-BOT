"""빌드한 exe 를 데모 모드로 잠깐 켜 보고, 켜지자마자 죽거나 빠진 파일이 없는지 본다 (CI, Windows).

지금까지는 빌드한 exe 를 한 번도 켜 보지 않고 배포했다. 자동 업데이트(12-25)가 생겨 사람이 보지 않는 사이에 설치되므로,
'켜지지도 않는 빌드'는 배포 전에 걸러 낸다. (켜진 뒤의 문제는 앱의 시작 점검과 되돌리기가 맡는다)

기본 (창 없이):
- 프로세스가 run_s 초 동안 살아 있는가
- 화면 서버가 응답하는가 (토큰 없이 부르면 403: 떠 있다는 뜻)
- 기록(bot.log·crash.log)에 모듈을 못 찾는 오류(ModuleNotFoundError·ImportError)나 설치 점검 경고가 없는가

--window (창을 띄워서, Windows 에서만 뜻이 있다):
- 전용 창(pywebview)으로 켜지는가
- 켜져 있는 동안 한 번 더 실행하면 두 번째 실행이 조용히 끝나고 켜져 있는 쪽이 창을 앞으로 가져오는가 (core/show_signal.py)
- --tray 로 켜면 트레이로 숨고, 한 번 더 실행하면 다시 꺼내는가
  (개발 PC 에서는 Windows 창 조작을 확인할 수 없어 여기서 본다. CI 환경에 화면·트레이가 없을 수 있어 참고용 단계로 돌린다)

배포할 폴더는 건드리지 않는다: 폴더째 임시 위치에 복사해 그 사본을 켠다 (켜는 동안 생긴 파일이 설치 파일에 섞이지 않게).
설정·기록도 임시 폴더에 쓴다 (LOCALAPPDATA 를 바꿔서). 데모 모드라 주문·토스 로그인은 일어나지 않는다.
Windows 에서는 빈 키 보관함을 미리 만들어 시작 화면을 지나 데모 엔진까지 켜지게 한다 (엔진이 켜졌다는 기록도 확인).
그 밖의 환경에서는 시작 화면까지만 본다.

쓰는 법: python tools/smoke_exe.py dist\\DaytradeBot\\DaytradeBot.exe [초] [--window]
"""
from __future__ import annotations

import os
import shutil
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
VITALS = "프로그램 상태:"
# 켜진 뒤 주기 작업이 설치본에서 실패했다는 줄 (네트워크 탓이 아닌 것만)
JOB_BAD = ("찌꺼기 정리 실패", "자동 실행 항목 확인 실패", "프로그램 상태 기록 실패", "매매 기록 백업 실패", "뒤에서 돌던 작업이 오류로 끝났습니다")


def judge(alive: bool, up: bool, bot_log: str, crash_log: str, engines: bool = False, jobs: bool = False) -> list[str]:
    """문제 목록 (빈 목록이면 통과). engines: 데모 엔진까지 켜지는 것을 기대하는가.
    jobs: 켜진 뒤 주기 작업(정리·상태 기록)이 한 번 돌 만큼 오래 켜 뒀는가 (그러면 상태 줄이 있어야 한다)."""
    out = []
    if not up:
        out.append("화면 서버가 뜨지 않았습니다")
    if not alive:
        out.append("프로세스가 도중에 꺼졌습니다")
    if engines and up and ENGINE_UP not in bot_log:
        out.append("데모 엔진이 켜졌다는 기록이 없습니다")
    if jobs and engines and up and alive and VITALS not in bot_log:
        out.append("'프로그램 상태' 줄이 없습니다 (주기 작업이 돌지 않음)")
    bad = scan(bot_log) + scan(crash_log)
    bad += [ln.strip()[:300] for ln in bot_log.splitlines() if any(w in ln for w in ENGINE_DEAD + JOB_BAD)]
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


def stage_copy(exe: Path, base: Path) -> Path:
    """배포 폴더를 건드리지 않게 사본에서 켠다 (폴더 빌드면 폴더째, 단일 exe 면 파일만). 사본의 exe 경로를 돌려준다."""
    dst = base / "app"
    if (exe.parent / "_internal").is_dir():
        shutil.copytree(exe.parent, dst)
    else:
        dst.mkdir(parents=True, exist_ok=True)
        shutil.copy2(exe, dst / exe.name)
    return dst / exe.name


class Run:
    """exe 한 번 실행 (임시 폴더의 사본 · 임시 기록 폴더)."""

    def __init__(self, exe: Path, port: int, extra: list[str] | None = None):
        self.base = Path(tempfile.mkdtemp(prefix="dtb_smoke_"))
        self.exe = stage_copy(Path(exe), self.base)
        self.port = port
        # DAYTRADE_SMOKE: 데모 모드에서 정리·상태 기록 같은 주기 작업을 켜진 뒤 12초에 한 번 돌게 한다 (main._startup_delay)
        self.env = dict(os.environ, LOCALAPPDATA=str(self.base), DAYTRADE_SMOKE="1")
        self.data = self.base / "DaytradeBot" / "data"
        self.engines = prepare_keys(self.data)
        self.args = ["--mode", "demo", "--port", str(port)] + list(extra or [])
        print(f"[smoke] 실행: {self.exe.name} {' '.join(self.args)} (사본 {self.exe.parent}, 데모 엔진까지: {'예' if self.engines else '아니오'})")
        self.p = subprocess.Popen([str(self.exe)] + self.args, env=self.env, cwd=str(self.base))

    def wait_up(self, timeout: float = 120.0) -> bool:
        t0 = time.time()
        while time.time() - t0 < timeout and self.p.poll() is None:
            if server_up(self.port):
                print(f"[smoke] 화면 서버 응답 ({time.time() - t0:.0f}초)")
                return True
            time.sleep(1)
        print("[smoke] 화면 서버 응답 없음")
        return False

    def alive(self) -> bool:
        return self.p.poll() is None

    def again(self, timeout: float = 25.0) -> tuple[int | None, float]:
        """같은 설정으로 한 번 더 실행한다. (끝난 코드 또는 None=끝나지 않아 강제로 끔, 걸린 초)"""
        t0 = time.time()
        p2 = subprocess.Popen([str(self.exe), "--mode", "demo", "--port", str(self.port)], env=self.env, cwd=str(self.base))
        try:
            return p2.wait(timeout), time.time() - t0
        except subprocess.TimeoutExpired:
            p2.kill()
            return None, time.time() - t0

    def logs(self) -> tuple[str, str]:
        return read(self.data / "bot.log"), read(self.data / "crash.log")

    def stop(self) -> None:
        if self.p.poll() is None:
            self.p.kill()
            try:
                self.p.wait(10)
            except Exception:  # noqa: BLE001
                pass

    def tail(self, n: int = 25) -> None:
        bot_log, crash_log = self.logs()
        print(f"[smoke] bot.log {len(bot_log.splitlines())}줄, crash.log {len(crash_log.splitlines())}줄")
        for ln in bot_log.splitlines()[-n:]:
            print("   | " + ln[:220])


SHOWN = "한 번 더 실행되어"
TRAYED = "창을 트레이로 숨겼습니다"
WINDOW_BAD = ("창을 앞으로 가져오지 못함", "트레이 복원 실패", "트레이 아이콘을 만들지 못했습니다", "창 다시 띄우기 감시를 시작하지 못함")


def judge_again(alive: bool, code: int | None, took: float, bot_log: str, tray: bool = False, trayed: bool = True) -> list[str]:
    """한 번 더 실행했을 때의 문제 목록 (빈 목록이면 통과)."""
    out = []
    if not alive:
        out.append("켜져 있던 쪽이 꺼졌습니다")
    if code is None:
        out.append(f"두 번째 실행이 {took:.0f}초 안에 끝나지 않았습니다 (안내 창으로 빠졌거나 멈춤)")
    elif code != 0:
        out.append(f"두 번째 실행이 오류 코드 {code} 로 끝났습니다")
    if SHOWN not in bot_log:
        out.append("켜져 있던 쪽에 창을 다시 띄웠다는 기록이 없습니다")
    if tray and not trayed:
        out.append("--tray 로 켰는데 트레이로 숨었다는 기록이 없습니다")
    out += [f"기록: {ln.strip()[:200]}" for ln in bot_log.splitlines() if any(w in ln for w in WINDOW_BAD)]
    return out


def worker_check(exe: Path, base: Path) -> list[str]:
    """리플레이 작업 프로세스(exe --replay-worker)를 실제로 띄워 가짜 시세 하루를 계산시켜 본다 (12-26).
    설치본에서 이 길이 막히면 프로그램은 예전 방식으로 조용히 되돌아가므로, 여기서 잡지 않으면 모른다."""
    try:
        sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
        from datetime import date, datetime, timedelta

        from backtest import replay_worker as rw
        from backtest.barstore import BarStore
        from backtest.market_replay import ReplayDataset
        from core.market import KR
        from storage.logger_db import LoggerDB
        days = [date(2026, 12, 14) + timedelta(days=i) for i in range(4)]            # 월~목
        path = base / "smoke_cache.sqlite3"
        db = LoggerDB(str(path), "cache")
        syms = ["111110", "222220"]
        for k, sym in enumerate(syms):
            for d in days:
                t0 = datetime.combine(d, datetime.min.time(), tzinfo=KR.tz).replace(hour=9)
                px = 10_000.0 * (k + 1)
                db.cache_candles(sym, "1m", [((t0 + timedelta(minutes=i)).isoformat(), px, px + 20, px - 20, px + (i % 3) * 5, 50_000.0)
                                             for i in range(390)])
        db.close()
        ds = ReplayDataset({}, {(sym, d): 9_700.0 * (k + 1) for k, sym in enumerate(syms) for d in days},
                           {sym: sym for sym in syms}, {d: syms for d in days[1:]},
                           store=BarStore(str(path), KR.tz.key, KR.open_hm, days))
        env_keep = dict(os.environ)
        os.environ["LOCALAPPDATA"] = str(base)                      # 작업 프로세스도 임시 기록 폴더를 쓰게
        w = rw.ReplayWorker([str(exe), rw.FLAG], start_timeout=120)
        try:
            t0 = time.time()
            pid = w.start().ping()
            w.init(ds)
            res = w.day("KR", {"scanner.min_trading_amount": 0, "scanner.min_rvol": 0}, "", days[-1])
            print(f"[smoke] 리플레이 작업 프로세스: pid {pid}, 하루 계산 {res} ({time.time() - t0:.1f}초)")
            if res.get("day") != days[-1].isoformat():
                return [f"작업 프로세스가 다른 날을 돌려줌: {res}"]
        finally:
            w.close()
            ds.close()
            os.environ.clear()
            os.environ.update(env_keep)
        return []
    except Exception as e:  # noqa: BLE001
        return [f"리플레이 작업 프로세스 실패: {type(e).__name__}: {e}"]


def headless(exe: Path, run_s: float) -> int:
    r = Run(exe, PORT, ["--headless"])
    wk: list[str] = []
    try:
        up = r.wait_up()
        t1 = time.time()
        while up and time.time() - t1 < run_s and r.alive():
            time.sleep(1)
        alive = r.alive()
        wk = worker_check(r.exe, r.base)             # 본 프로그램이 켜져 있는 동안 작업 프로세스를 띄운다 (실제 상황과 같게)
    finally:
        r.stop()
    bot_log, crash_log = r.logs()
    issues = judge(alive, up, bot_log, crash_log, r.engines, jobs=run_s >= 30) + wk
    r.tail()
    for ln in bot_log.splitlines():
        if VITALS in ln or "찌꺼기" in ln or "하루에 한 번만 경고" in ln:
            print("[smoke] 주기 작업 기록: " + ln.strip()[:220])
    for i in issues:
        print("[smoke] 실패: " + i)
    print("[smoke] 통과" if not issues else "[smoke] 실패")
    return 1 if issues else 0


def window(exe: Path) -> int:
    bad = 0
    for tray in (False, True):
        label = "트레이로 시작" if tray else "창으로 시작"
        r = Run(exe, PORT + (2 if tray else 1), ["--tray"] if tray else [])
        shown_s = 0.0
        try:
            up = r.wait_up()
            time.sleep(15)                           # 창·엔진이 준비되고, --tray 면 트레이로 숨을 시간
            trayed = TRAYED in r.logs()[0]
            code, took = r.again() if up and r.alive() else (None, 0.0)
            # 12-29 (빌드 194): 기록을 2초만 기다려 한 번 실패로 나왔다 (앞뒤 빌드는 통과). 늦은 것과 멈춘 것을 가르려고 12초까지 본다
            t0 = time.time()
            while time.time() - t0 < 12 and SHOWN not in r.logs()[0]:
                time.sleep(0.5)
            shown_s = time.time() - t0
            alive = r.alive()
        finally:
            r.stop()
        bot_log, crash_log = r.logs()
        issues = judge(alive, up, bot_log, crash_log, r.engines) + judge_again(alive, code, took, bot_log, tray, trayed)
        r.tail(18)
        print(f"[smoke] {label}: 두 번째 실행 코드 {code}, {took:.1f}초, 창이 나오기까지 {shown_s:.1f}초" + (f", 트레이로 숨음: {'예' if trayed else '아니오'}" if tray else ""))
        for i in issues:
            print(f"[smoke] {label} 실패: " + i)
        print(f"[smoke] {label} " + ("통과" if not issues else "실패"))
        bad += bool(issues)
    return 1 if bad else 0


def main(argv: list[str]) -> int:
    _utf8_out()
    args = [a for a in argv if not a.startswith("--")]
    if not args:
        print(__doc__)
        return 2
    exe = Path(args[0]).resolve()
    if "--window" in argv:
        return window(exe)
    return headless(exe, float(args[1]) if len(args) > 1 else 45.0)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
