"""앱 안 업데이트: GitHub builds 브랜치의 version.json 을 보고 새 설치 파일을 받아 조용히 설치한다.

- version.json: {"version": "1.1.42", "sha": "...", "setup": "DaytradeBot-Setup.exe", "sha256": "...", "size": 123, "built_at": "..."}
- 받은 설치 파일은 sha256 을 확인한 뒤에만 실행한다.
- builds 브랜치의 '지금 커밋'을 GitHub API 로 먼저 묻고, 그 커밋에 고정된 주소로 version.json 과 설치 파일을 받는다.
  (12-09: 브랜치 주소는 GitHub 파일 서버가 최대 5분 예전 파일을 주어, 새 버전을 올린 직후엔 앱이 못 보거나
  version.json 과 설치 파일이 서로 다른 버전이 될 수 있었다. 커밋 주소는 내용이 바뀌지 않아 늘 맞다)
- 설치는 프로그램이 완전히 꺼진 뒤 시작되고, 설치가 끝나면 프로그램이 다시 켜진다 (설치 파일의 [Run]).
- 12-10: 화면만 바뀐 버전은 다시 켜지 않고 화면 파일만 바꿔 끼운다 (core/ui_patch.py).
  새 버전 설치 파일은 미리 받아 둔다 (누르면 바로 설치). 새 버전이 켜진 뒤 시작 점검을 통과하지 못하거나
  곧바로 꺼지면 업데이트 배치가 이전 버전 설치 파일로 되돌린다.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import subprocess
import time
import sys
from pathlib import Path

import aiohttp

from config.settings import DATA_DIR, ROOT

log = logging.getLogger("updater")

REPO = os.environ.get("UPDATE_REPO", "kammy0328/DAYTRADE-BOT")
BRANCH = os.environ.get("UPDATE_BRANCH", "builds")
BASE = f"https://raw.githubusercontent.com/{REPO}/{BRANCH}"
RAW = f"https://raw.githubusercontent.com/{REPO}"
API_COMMIT = f"https://api.github.com/repos/{REPO}/commits/{BRANCH}"


def build_info() -> dict:
    try:
        return json.loads((ROOT / "build_info.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"version": "dev"}


def _sha(p: Path) -> str:
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest().lower()


def _ver(v: str) -> tuple:
    try:
        return tuple(int(x) for x in str(v).split("."))
    except ValueError:
        return ()


# 업데이트 배치가 '설치가 끝났다'고 보는 조건 (설치 폴더 기준): 설치 목록에 새 버전이 적혀 있고 아래 파일이 있을 것.
# 이미 설치돼 있는 예전 버전이 새 버전을 깔 때 '자기가 아는' 이 경로로 확인한다. 새 빌드에 이 파일이 없으면(쓰는 라이브러리가
# 파일 위치를 바꾸는 등) 모든 PC 의 업데이트가 '설치 안 됨'으로 끝나 이전 버전으로 되돌아간다.
# → 여기서 경로를 빼거나 바꾸지 말 것. tools/bundle_check.py 가 빌드마다 이 파일들이 있는지 확인한다 (12-25).
INSTALL_MANIFEST = "install_manifest.json"
INSTALL_CHECK_FILES = ("_internal\\ui\\static\\app.js",
                       "_internal\\webview\\lib\\runtimes\\win-arm64\\native\\WebView2Loader.dll")


def upd_dir() -> Path:
    return DATA_DIR / "update"


def health_file(version: str, ok: bool) -> Path:
    return upd_dir() / f"health-{version}.{'ok' if ok else 'bad'}"


SETUP_RE = re.compile(r"^DaytradeBot-Setup-(\d+(?:\.\d+)+)\.(exe|log|log\.retry|rollback\.log)$")


class Updater:
    def __init__(self, session_factory=None, base: str = BASE, api: str | None = None, raw: str | None = None):
        bi = build_info()
        self.build = self.current = bi.get("version", "dev")
        self.code_hash = bi.get("code_hash") or ""
        self.ui_version = ""                 # 화면만 업데이트한 버전 (refresh_ui 가 채움)
        self.prefetched = ""                 # 미리 받아 둔 설치 파일 버전
        self.notice = ""                     # 지난 업데이트가 되돌려졌을 때 알림
        self.skipped = self._read(upd_dir() / "skip.json")
        self.base = base
        # 커밋 고정 주소: 기본 저장소일 때만 (테스트처럼 base 를 직접 주면 api 도 같이 줘야 쓴다)
        self.api = api if api is not None else (API_COMMIT if base == BASE else None)
        self.raw = raw if raw is not None else RAW
        self.commit = ""
        self._dl_base = base
        self.latest: dict | None = None
        self.state = ""          # "" | checking | downloading | ready | installing | error
        self.error = ""
        self.progress = 0.0
        self._sf = session_factory or (lambda: aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=600),
                                                                     trust_env=True))

    @property
    def installable(self) -> bool:
        return getattr(sys, "frozen", False) and sys.platform == "win32"

    @staticmethod
    def _read(p: Path) -> dict:
        try:
            return json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}

    def refresh_ui(self) -> None:
        """화면 패치가 있으면 보이는 버전을 그 버전으로."""
        from core import ui_patch
        a = ui_patch.active(self.code_hash, self.build)
        self.ui_version = a[1] if a else ""
        self.current = self.ui_version or self.build

    @property
    def available(self) -> bool:
        if not self.latest or self.current == "dev":
            return False
        lv = self.latest.get("version", "")
        if lv and lv == self.skipped.get("version"):
            return False                     # 시작 점검에 실패해 되돌린 버전은 다시 권하지 않음 (다음 버전부터)
        a, b = _ver(lv), _ver(self.current)
        return bool(a and b and a > b)

    @property
    def ui_only(self) -> bool:
        """새 버전이 화면만 바뀌었나 (매매 코드 지문이 같고 화면 묶음이 있음)."""
        li = self.latest or {}
        return bool(self.available and self.code_hash and li.get("code_hash") == self.code_hash
                    and li.get("ui_zip") and li.get("ui_sha256"))

    def status(self) -> dict:
        return {"current": self.current, "build": self.build, "latest": (self.latest or {}).get("version"),
                "ui_only": self.ui_only, "prefetched": bool(self.prefetched and self.prefetched == (self.latest or {}).get("version")),
                "skipped": self.skipped or None, "notice": self.notice,
                "available": self.available, "installable": self.installable, "state": self.state,
                "error": self.error, "progress": round(self.progress, 3),
                "built_at": (self.latest or {}).get("built_at"), "notes": (self.latest or {}).get("notes") or "",
                "issues": list(getattr(self, "issues", []) or [])}

    async def _pinned(self, s) -> str:
        """builds 브랜치의 지금 커밋 주소. API 가 안 되면(요청 한도 등) 예전처럼 브랜치 주소."""
        if not self.api:
            return self.base
        try:
            async with s.get(self.api, headers={"Accept": "application/vnd.github.sha", "User-Agent": "DaytradeBot"}) as r:
                if r.status == 200:
                    sha = (await r.text()).strip()
                    if re.fullmatch(r"[0-9a-f]{40}", sha):
                        self.commit = sha
                        return f"{self.raw}/{sha}"
        except Exception:  # noqa: BLE001
            pass
        return self.base

    async def check(self) -> dict:
        self.state, self.error = "checking", ""
        try:
            async with self._sf() as s:
                base = await self._pinned(s)
                async with s.get(f"{base}/version.json") as r:
                    if r.status != 200:
                        raise RuntimeError(f"HTTP {r.status}")
                    self.latest = json.loads(await r.text())
                self._dl_base = base            # 설치 파일도 같은 커밋에서 (version.json 과 짝이 맞게)
            self.state = ""
        except Exception as e:  # noqa: BLE001
            self.state, self.error = "error", f"업데이트 확인 실패: {e}"
        return self.status()

    async def download(self) -> Path:
        if not self.latest:
            await self.check()
        info = self.latest or {}
        name = info.get("setup", "DaytradeBot-Setup.exe")
        dest_dir = DATA_DIR / "update"
        dest_dir.mkdir(parents=True, exist_ok=True)
        dest = dest_dir / f"{Path(name).stem}-{info.get('version', 'new')}.exe"
        if info.get("sha256") and dest.is_file() and _sha(dest) == str(info["sha256"]).lower():
            self.state, self.progress, self.prefetched = "ready", 1.0, str(info.get("version", ""))
            return dest                          # 미리 받아 둔 파일 (검증 통과) → 바로 설치
        self.state, self.progress = "downloading", 0.0
        h = hashlib.sha256()
        size = int(info.get("size") or 0)
        got = 0
        part = dest.with_suffix(".part")
        async with self._sf() as s:
            async with s.get(f"{self._dl_base or self.base}/{name}") as r:
                if r.status != 200:
                    self.state = "error"
                    raise RuntimeError(f"설치 파일 다운로드 실패 (HTTP {r.status})")
                with open(part, "wb") as f:
                    async for chunk in r.content.iter_chunked(1 << 16):
                        f.write(chunk)
                        h.update(chunk)
                        got += len(chunk)
                        if size:
                            self.progress = got / size
        if info.get("sha256") and h.hexdigest().lower() != str(info["sha256"]).lower():
            part.unlink(missing_ok=True)
            self.state = "error"
            raise RuntimeError("설치 파일 검증 실패 (sha256 불일치). 업데이트하지 않았습니다")
        part.replace(dest)                       # 다 받은 뒤에만 이름을 바꿔, 받다 끊긴 파일을 설치하지 않게
        self.state, self.progress, self.prefetched = "ready", 1.0, str(info.get("version", ""))
        return dest

    async def prefetch(self) -> bool:
        """새 버전 설치 파일을 미리 받아 둔다 (화면만 바뀐 버전은 받을 게 작아 필요 없음). 실패해도 조용히."""
        if not (self.available and self.installable and not self.ui_only):
            return False
        if self.prefetched == (self.latest or {}).get("version") or self.state in ("downloading", "installing"):
            return False
        try:
            await self.download()
            self.state = ""
            log.info("새 버전 v%s 설치 파일을 미리 받아 뒀습니다", self.prefetched)
            return True
        except Exception as e:  # noqa: BLE001
            self.state = ""
            log.info("설치 파일 미리 받기 실패 (누를 때 다시 받음): %s", e)
            return False

    async def download_ui(self) -> bytes:
        """화면 묶음(ui.zip)을 받아 sha256 을 확인한다."""
        info = self.latest or {}
        async with self._sf() as s:
            async with s.get(f"{self._dl_base or self.base}/{info['ui_zip']}") as r:
                if r.status != 200:
                    raise RuntimeError(f"화면 파일 다운로드 실패 (HTTP {r.status})")
                data = await r.read()
        if hashlib.sha256(data).hexdigest().lower() != str(info["ui_sha256"]).lower():
            raise RuntimeError("화면 파일 검증 실패 (sha256 불일치). 업데이트하지 않았습니다")
        return data

    # ------------------------------------------------------------ 시작 점검 · 되돌리기
    def prev_setup(self) -> Path | None:
        """지금 버전 설치 파일 (되돌릴 때 씀). 앱 안 업데이트로 설치했다면 update 폴더에 남아 있다."""
        p = upd_dir() / f"DaytradeBot-Setup-{self.build}.exe"
        return p if p.is_file() and p.stat().st_size > 1_000_000 else None

    def pending(self) -> dict:
        return self._read(upd_dir() / "pending.json")

    def clear_pending(self) -> None:
        (upd_dir() / "pending.json").unlink(missing_ok=True)

    def mark_health(self, version: str, ok: bool, why: str = "") -> None:
        upd_dir().mkdir(parents=True, exist_ok=True)
        health_file(version, ok).write_text(why or ("ok" if ok else "bad"), encoding="utf-8")

    def after_start(self) -> str:
        """켜질 때: 지난 업데이트가 되돌려졌거나 설치가 안 됐으면 알림 문구, 아니면 ''."""
        pend = self.pending()
        to = str(pend.get("to") or "")
        if not to or to == self.build:
            return ""
        self.clear_pending()
        bad = health_file(to, False)
        if bad.is_file():
            why = bad.read_text(encoding="utf-8", errors="replace")[:200]
            self.skipped = {"version": to, "why": why}
            (upd_dir() / "skip.json").write_text(json.dumps(self.skipped, ensure_ascii=False), encoding="utf-8")
            return f"새 버전 v{to} 이 시작 점검을 통과하지 못해 v{self.build} 로 되돌렸습니다 ({why})"
        return f"업데이트 설치가 끝나지 않아 v{self.build} 로 켜졌습니다. 다시 설치해 주세요"

    def prune(self) -> int:
        """오래된 설치 파일·로그 정리: 지금 버전(되돌리기용)과 최신 버전만 남긴다. 12-10: 80여 개 1.6GB 쌓여 있었다."""
        keep = {self.build, str((self.latest or {}).get("version") or "")}
        n = 0
        d = upd_dir()
        if not d.is_dir():
            return 0
        for p in d.iterdir():
            m = SETUP_RE.match(p.name)
            if m and m.group(1) not in keep:
                try:
                    p.unlink()
                    n += 1
                except OSError:
                    pass
            elif p.name.startswith("health-") and not any(p.name.startswith(f"health-{k}.") for k in keep):
                p.unlink(missing_ok=True)
        return n

    def write_script(self, setup: Path, app_exe: Path, prev: Path | None = None, to: str = "") -> Path:
        """업데이트용 배치 파일: 프로그램이 꺼질 때까지 잠깐 기다림 → 조용히 설치 → 설치가 끝나면 다시 실행.
        prev(지금 버전 설치 파일)가 있으면 새 버전을 지켜보다가, 시작 점검 실패(.bad)이거나 점검 전에 꺼지면 되돌린다."""
        bat = setup.with_name("run_update.bat")
        log_path = setup.with_suffix(".log")
        pid = os.getpid()
        image = re.split(r"[\\/]", str(app_exe))[-1]          # 실행 파일 이름만 (tasklist·taskkill 용)
        app_dir = str(app_exe)[: -len(image)].rstrip("\\/") or "."
        lock = setup.with_name("install.lock")
        # 12-10: 설치가 끝났는지 종료 코드로만 봐서, 성공해도 다시 설치를 돌리거나(두 번째 설치가 _internal 을 지우다
        # 파일이 쓰는 중이라 멈춤 → 설치가 반쯤 지워짐), 덜 된 설치로 프로그램을 켰다 → 설치된 버전·화면 파일·웹뷰 파일로 확인
        check = (f'findstr /C:"{to}" "{app_dir}\\{INSTALL_MANIFEST}" >nul 2>&1 && '
                 + "".join(f'if exist "{app_dir}\\{f}" ' for f in INSTALL_CHECK_FILES) + "set ok=1")
        verify = ["set ok=0", check] if to else ["set ok=1"]
        # 프로그램이 완전히 꺼질 때까지 기다린 뒤 설치한다 (최대 3분). 예전엔 3초만 기다려서, 아직 종료 중인
        # 프로그램이 파일을 잡고 있는 동안 설치가 _internal 을 지우고 다시 깔다 일부 파일(tzdata)이 빠진 적이 있다
        bat.write_text("\r\n".join([
            "@echo off",
            "chcp 65001 >nul",
            "set n=0",
            ":wait",
            f'tasklist /FI "PID eq {pid}" 2>nul | find " {pid} " >nul',
            "if errorlevel 1 goto go",
            "set /a n+=1",
            "if %n% geq 180 goto go",
            "ping -n 2 127.0.0.1 >nul",
            "goto wait",
            ":go",
            # 같은 업데이트 배치가 두 번 돌지 않게 (폴더 만들기는 한 번만 성공함)
            f'mkdir "{lock}" 2>nul || exit /b 0',
            f'taskkill /IM "{image}" /F >nul 2>&1',
            "ping -n 3 127.0.0.1 >nul",
            f'"{setup}" /VERYSILENT /SUPPRESSMSGBOXES /NORESTART /CLOSEAPPLICATIONS /LOG="{log_path}"',
            *verify,
            "if %ok%==1 goto installed",
            f'taskkill /IM "{image}" /F >nul 2>&1',
            "ping -n 8 127.0.0.1 >nul",
            f'"{setup}" /VERYSILENT /SUPPRESSMSGBOXES /NORESTART /CLOSEAPPLICATIONS /LOG="{log_path}.retry"',
            *verify,
            "if %ok%==1 goto installed",
        ] + ([                                           # 두 번 다 덜 됐으면 지금 버전으로 다시 설치
            f'"{prev}" /VERYSILENT /SUPPRESSMSGBOXES /NORESTART /CLOSEAPPLICATIONS /LOG="{prev.with_suffix(".restore.log")}"',
            f'echo 설치가 끝나지 않아 v{self.build} 로 다시 설치함> "{health_file(to, False)}"',
            f'rmdir "{lock}" 2>nul',
            "ping -n 2 127.0.0.1 >nul",
            f'start "" "{app_exe}"',
            "goto end",
        ] if prev and to else []) + [
            ":installed",
            f'rmdir "{lock}" 2>nul',
            "ping -n 2 127.0.0.1 >nul",
            f'start "" "{app_exe}"',
        ] + (self._watch_lines(prev, app_exe, image, to) if prev and to else [":end"]) + [""]), encoding="utf-8")
        return bat

    @staticmethod
    def _watch_lines(prev: Path, app_exe: Path, image: str, to: str) -> list[str]:
        ok, bad = health_file(to, True), health_file(to, False)
        return [
            # 최대 5분 지켜봄: 점검 통과(.ok) → 끝 / 실패(.bad) → 되돌림 / 20초 뒤부터 프로그램이 꺼져 있으면 → 되돌림
            "set m=0",
            ":watch",
            f'if exist "{ok}" goto end',
            f'if exist "{bad}" goto back',
            "set /a m+=1",
            "if %m% geq 150 goto end",
            "ping -n 3 127.0.0.1 >nul",
            "if %m% lss 10 goto watch",
            f'tasklist /FI "IMAGENAME eq {image}" 2>nul | find /I "{image}" >nul',
            "if errorlevel 1 (",
            f'  if not exist "{ok}" echo 켜진 뒤 점검 전에 꺼짐> "{bad}"',
            "  goto back",
            ")",
            "goto watch",
            ":back",
            f'taskkill /IM "{image}" /F >nul 2>&1',
            "ping -n 4 127.0.0.1 >nul",
            f'"{prev}" /VERYSILENT /SUPPRESSMSGBOXES /NORESTART /CLOSEAPPLICATIONS /LOG="{prev.with_suffix(".rollback.log")}"',
            "ping -n 2 127.0.0.1 >nul",
            f'start "" "{app_exe}"',
            ":end",
        ]

    def launch(self, setup: Path) -> None:
        """배치 파일을 창 없이 따로 실행하고 (프로그램은 바로 종료), 설치가 끝나면 배치가 프로그램을 다시 켠다."""
        if not self.installable:
            raise RuntimeError("설치형(Windows exe)에서만 자동 설치할 수 있습니다")
        to = str((self.latest or {}).get("version") or "")
        prev = self.prev_setup() if to and to != self.build else None
        upd_dir().mkdir(parents=True, exist_ok=True)
        for ok in (True, False):
            health_file(to, ok).unlink(missing_ok=True)
        (upd_dir() / "pending.json").write_text(json.dumps({"from": self.build, "to": to, "prev": str(prev or "")}),
                                              encoding="utf-8")
        lk = upd_dir() / "install.lock"                   # 지난 업데이트가 중간에 끊겨 남은 표시 (10분 넘은 것만)
        if lk.exists() and time.time() - lk.stat().st_mtime > 600:
            try:
                lk.rmdir()
            except OSError:
                pass
        bat = self.write_script(setup, Path(sys.executable), prev, to)
        # 검은 cmd 창이 보이지 않게: VBScript 로 배치를 '숨김(0)' 창으로 실행
        vbs = bat.with_suffix(".vbs")
        vbs.write_text('CreateObject("WScript.Shell").Run "cmd.exe /c """"' + str(bat) + '""""", 0, False\r\n',
                       encoding="utf-16")
        flags = 0x00000200 | 0x08000000                 # NEW_PROCESS_GROUP | CREATE_NO_WINDOW
        si = subprocess.STARTUPINFO() if hasattr(subprocess, "STARTUPINFO") else None
        if si is not None:
            si.dwFlags |= 0x00000001                     # STARTF_USESHOWWINDOW
            si.wShowWindow = 0                           # SW_HIDE
        for extra in (0x01000000, 0):                    # 작업 개체에서 빠져나오기 시도 → 안 되면 그냥
            try:
                subprocess.Popen(["wscript.exe", "//B", "//Nologo", str(vbs)], creationflags=flags | extra,
                                 close_fds=True, cwd=str(bat.parent), startupinfo=si)
                break
            except OSError:
                continue
        self.state = "installing"
