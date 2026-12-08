"""앱 안 업데이트: GitHub builds 브랜치의 version.json 을 보고 새 설치 파일을 받아 조용히 설치한다.

- version.json: {"version": "1.1.42", "sha": "...", "setup": "DaytradeBot-Setup.exe", "sha256": "...", "size": 123, "built_at": "..."}
- 받은 설치 파일은 sha256 을 확인한 뒤에만 실행한다.
- builds 브랜치의 '지금 커밋'을 GitHub API 로 먼저 묻고, 그 커밋에 고정된 주소로 version.json 과 설치 파일을 받는다.
  (12-09: 브랜치 주소는 GitHub 파일 서버가 최대 5분 예전 파일을 주어, 새 버전을 올린 직후엔 앱이 못 보거나
  version.json 과 설치 파일이 서로 다른 버전이 될 수 있었다. 커밋 주소는 내용이 바뀌지 않아 늘 맞다)
- 설치는 프로그램이 완전히 꺼진 뒤 시작되고, 설치가 끝나면 프로그램이 다시 켜진다 (설치 파일의 [Run]).
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import subprocess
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


def _ver(v: str) -> tuple:
    try:
        return tuple(int(x) for x in str(v).split("."))
    except ValueError:
        return ()


class Updater:
    def __init__(self, session_factory=None, base: str = BASE, api: str | None = None, raw: str | None = None):
        self.current = build_info().get("version", "dev")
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

    @property
    def available(self) -> bool:
        if not self.latest or self.current == "dev":
            return False
        a, b = _ver(self.latest.get("version", "")), _ver(self.current)
        return bool(a and b and a > b)

    def status(self) -> dict:
        return {"current": self.current, "latest": (self.latest or {}).get("version"),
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
        self.state, self.progress = "downloading", 0.0
        h = hashlib.sha256()
        size = int(info.get("size") or 0)
        got = 0
        async with self._sf() as s:
            async with s.get(f"{self._dl_base or self.base}/{name}") as r:
                if r.status != 200:
                    raise RuntimeError(f"설치 파일 다운로드 실패 (HTTP {r.status})")
                with open(dest, "wb") as f:
                    async for chunk in r.content.iter_chunked(1 << 16):
                        f.write(chunk)
                        h.update(chunk)
                        got += len(chunk)
                        if size:
                            self.progress = got / size
        if info.get("sha256") and h.hexdigest().lower() != str(info["sha256"]).lower():
            dest.unlink(missing_ok=True)
            self.state = "error"
            raise RuntimeError("설치 파일 검증 실패 (sha256 불일치). 업데이트하지 않았습니다")
        self.state, self.progress = "ready", 1.0
        return dest

    def write_script(self, setup: Path, app_exe: Path) -> Path:
        """업데이트용 배치 파일: 프로그램이 꺼질 때까지 잠깐 기다림 → 조용히 설치 → 설치가 끝나면 다시 실행."""
        bat = setup.with_name("run_update.bat")
        log_path = setup.with_suffix(".log")
        pid = os.getpid()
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
            "ping -n 3 127.0.0.1 >nul",
            f'"{setup}" /VERYSILENT /SUPPRESSMSGBOXES /NORESTART /CLOSEAPPLICATIONS /LOG="{log_path}"',
            "if errorlevel 1 (",
            "  ping -n 6 127.0.0.1 >nul",
            f'  "{setup}" /VERYSILENT /SUPPRESSMSGBOXES /NORESTART /CLOSEAPPLICATIONS /LOG="{log_path}.retry"',
            ")",
            "ping -n 2 127.0.0.1 >nul",
            f'start "" "{app_exe}"',
            "",
        ]), encoding="utf-8")
        return bat

    def launch(self, setup: Path) -> None:
        """배치 파일을 창 없이 따로 실행하고 (프로그램은 바로 종료), 설치가 끝나면 배치가 프로그램을 다시 켠다."""
        if not self.installable:
            raise RuntimeError("설치형(Windows exe)에서만 자동 설치할 수 있습니다")
        bat = self.write_script(setup, Path(sys.executable))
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
