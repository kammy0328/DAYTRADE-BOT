"""앱 안 업데이트: GitHub builds 브랜치의 version.json 을 보고 새 설치 파일을 받아 조용히 설치한다.

- version.json: {"version": "1.1.42", "sha": "...", "setup": "DaytradeBot-Setup.exe", "sha256": "...", "size": 123, "built_at": "..."}
- 받은 설치 파일은 sha256 을 확인한 뒤에만 실행한다.
- 설치는 프로그램이 완전히 꺼진 뒤 시작되고, 설치가 끝나면 프로그램이 다시 켜진다 (설치 파일의 [Run]).
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import subprocess
import sys
from pathlib import Path

import aiohttp

from config.settings import DATA_DIR, ROOT

log = logging.getLogger("updater")

REPO = os.environ.get("UPDATE_REPO", "kammy0328/DAYTRADE-BOT")
BRANCH = os.environ.get("UPDATE_BRANCH", "builds")
BASE = f"https://raw.githubusercontent.com/{REPO}/{BRANCH}"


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
    def __init__(self, session_factory=None, base: str = BASE):
        self.current = build_info().get("version", "dev")
        self.base = base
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
                "built_at": (self.latest or {}).get("built_at")}

    async def check(self) -> dict:
        self.state, self.error = "checking", ""
        try:
            async with self._sf() as s:
                async with s.get(f"{self.base}/version.json") as r:
                    if r.status != 200:
                        raise RuntimeError(f"HTTP {r.status}")
                    self.latest = json.loads(await r.text())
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
            async with s.get(f"{self.base}/{name}") as r:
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

    def launch(self, setup: Path) -> None:
        """프로그램이 꺼질 시간을 3초 준 뒤 조용히 설치 → 설치가 끝나면 설치 파일이 프로그램을 다시 켠다."""
        if not self.installable:
            raise RuntimeError("설치형(Windows exe)에서만 자동 설치할 수 있습니다")
        cmd = (f'ping -n 4 127.0.0.1 >nul & "{setup}" /VERYSILENT /SUPPRESSMSGBOXES /NORESTART '
               f'/CLOSEAPPLICATIONS /LOG="{setup.with_suffix(".log")}"')
        flags = 0x00000008 | 0x00000200 | 0x08000000   # DETACHED_PROCESS | NEW_PROCESS_GROUP | NO_WINDOW
        subprocess.Popen(["cmd", "/c", cmd], creationflags=flags, close_fds=True)
        self.state = "installing"
