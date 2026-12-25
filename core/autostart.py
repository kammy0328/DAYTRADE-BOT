"""Windows 를 켤 때 단타봇을 자동으로 실행 (12-25 사용자 요청: 앱이 꺼져 있던 12-15~22 에는 기록이 비어 있다).

- 현재 사용자의 시작 프로그램 레지스트리(HKCU\\...\\Run)에 `"DaytradeBot.exe" --tray` 한 줄을 넣는다. 창 없이 트레이에서 시작한다.
- 설치 프로그램의 '자동 실행' 선택이나 tools\\autostart_on.bat 이 만든 시작 프로그램 폴더 바로가기(DaytradeBot.lnk)가 이미 있으면
  켜진 것으로 본다. 여기서 켜면 그 바로가기는 지우고 레지스트리 한 줄만 남긴다 (둘 다 있으면 로그인할 때 두 번 실행된다).
- 설치형(Windows exe)에서만 동작한다. 그 밖의 실행에서는 supported=False.
"""
from __future__ import annotations

import logging
import os
import sys
from pathlib import Path

log = logging.getLogger("autostart")

RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
NAME = "DaytradeBot"
LNK = "DaytradeBot.lnk"
ARG = "--tray"


def _winreg():
    try:
        import winreg  # type: ignore[import-not-found]
        return winreg
    except ImportError:
        return None


def supported() -> bool:
    return sys.platform == "win32" and bool(getattr(sys, "frozen", False)) and _winreg() is not None


def exe_path() -> str:
    return str(Path(sys.executable).resolve())


def command(exe: str | None = None) -> str:
    return f'"{exe or exe_path()}" {ARG}'


def lnk_path() -> Path | None:
    """시작 프로그램 폴더의 바로가기 (설치 프로그램·배치 파일이 만드는 것)."""
    base = os.environ.get("APPDATA")
    return Path(base) / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup" / LNK if base else None


def _read(reg) -> str | None:
    try:
        with reg.OpenKey(reg.HKEY_CURRENT_USER, RUN_KEY, 0, reg.KEY_READ) as k:
            v, _ = reg.QueryValueEx(k, NAME)
            return str(v)
    except OSError:
        return None


def state(reg=None, lnk: Path | None = None, ok: bool | None = None) -> dict:
    """{"supported", "on", "tray"(트레이에서 조용히 시작하나), "via"(run|lnk|"")}"""
    ok = supported() if ok is None else ok
    reg = reg or _winreg()
    if not ok or reg is None:
        return {"supported": False, "on": False, "tray": False, "via": ""}
    val = _read(reg)
    lnk = lnk if lnk is not None else lnk_path()
    has_lnk = bool(lnk and lnk.exists())
    if val:
        return {"supported": True, "on": True, "tray": ARG in val, "via": "run"}
    return {"supported": True, "on": has_lnk, "tray": False, "via": "lnk" if has_lnk else ""}


def enable(reg=None, lnk: Path | None = None, exe: str | None = None, ok: bool | None = None) -> tuple[bool, str]:
    ok = supported() if ok is None else ok
    reg = reg or _winreg()
    if not ok or reg is None:
        return False, "설치형(Windows)에서만 쓸 수 있습니다"
    try:
        with reg.CreateKeyEx(reg.HKEY_CURRENT_USER, RUN_KEY, 0, reg.KEY_SET_VALUE) as k:
            reg.SetValueEx(k, NAME, 0, reg.REG_SZ, command(exe))
    except OSError as e:
        return False, f"자동 실행을 켜지 못했습니다 ({type(e).__name__})"
    lnk = lnk if lnk is not None else lnk_path()
    try:                                              # 같은 일을 하는 바로가기가 있으면 지운다 (두 번 실행 방지)
        if lnk and lnk.exists():
            lnk.unlink()
    except OSError:
        log.info("시작 프로그램 폴더의 바로가기를 지우지 못했습니다 (로그인할 때 두 번 실행될 수 있음)")
    return True, "Windows 를 켜면 트레이에서 자동으로 시작합니다"


def disable(reg=None, lnk: Path | None = None, ok: bool | None = None) -> tuple[bool, str]:
    ok = supported() if ok is None else ok
    reg = reg or _winreg()
    if not ok or reg is None:
        return False, "설치형(Windows)에서만 쓸 수 있습니다"
    try:
        with reg.OpenKey(reg.HKEY_CURRENT_USER, RUN_KEY, 0, reg.KEY_SET_VALUE) as k:
            reg.DeleteValue(k, NAME)
    except FileNotFoundError:
        pass
    except OSError as e:
        return False, f"자동 실행을 끄지 못했습니다 ({type(e).__name__})"
    lnk = lnk if lnk is not None else lnk_path()
    try:
        if lnk and lnk.exists():
            lnk.unlink()
    except OSError as e:
        return False, f"시작 프로그램 폴더의 바로가기를 지우지 못했습니다 ({type(e).__name__})"
    return True, "자동 실행을 껐습니다"


def heal(reg=None, lnk: Path | None = None, exe: str | None = None, ok: bool | None = None) -> bool:
    """켤 때마다: 레지스트리로 켜 둔 상태면 경로가 지금 exe 와 맞는지, 바로가기가 다시 생겨 겹치지 않는지 맞춘다. 고쳤으면 True.
    (설치 프로그램에서 '자동 실행'을 골랐던 PC 는 업데이트 때마다 바로가기를 다시 만든다)"""
    ok = supported() if ok is None else ok
    reg = reg or _winreg()
    if not ok or reg is None:
        return False
    val = _read(reg)
    if not val:
        return False
    lnk = lnk if lnk is not None else lnk_path()
    want = command(exe)
    if val != want or (lnk and lnk.exists()):
        return enable(reg, lnk, exe, ok)[0]
    return False
