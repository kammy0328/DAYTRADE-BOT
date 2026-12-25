"""설치본(exe)에 우리 코드가 빠짐없이 들어갔는지 확인한다 (빌드 직후 CI 에서 실행, 빠진 것이 있으면 빌드 실패).

12-25 에 찾은 것
- core/cleanup.py(찌꺼기 정리)가 exe 에 들어 있지 않았다. main.py 가 `__import__("core.cleanup")` 처럼 글자로 불러서
  빌드 도구(PyInstaller)가 이 파일이 쓰이는 줄 몰랐다 → 설치본에서는 12-11 부터 정리가 한 번도 돌지 않았고, 오류는
  보이지 않는 단계(DEBUG)로만 남아 아무도 몰랐다.
- 워크플로의 `--collect-submodules intel/backtest` 는 `pyinstaller` 명령으로 부르면 아무 일도 하지 않았다 (그 명령은 저장소
  폴더를 모듈 검색 경로에 넣지 않아 패키지를 찾지 못하고, 경고도 없다). `python -m PyInstaller` 로 불러야 동작한다.

쓰는 법
  python tools/bundle_check.py dist\\DaytradeBot\\DaytradeBot.exe --static dist\\DaytradeBot\\_internal\\ui\\static ^
      --dist dist\\DaytradeBot --version 1.1.176
  --dist: 설치 폴더가 될 폴더. 이미 설치된 예전 버전이 업데이트할 때 확인하는 파일(core/updater.py INSTALL_CHECK_FILES)이 있는지 본다
  (빠진 것이 있으면 목록을 찍고 1 로 끝난다. exe 를 읽을 수 없으면 경고만 하고 0: 검사 도구 탓에 배포가 막히지 않게)

테스트(tests/test_bundle_check.py)는 여기의 함수로 저장소 쪽 규칙을 본다: 우리 패키지가 워크플로의 수집 목록에 모두 있는지,
글자로 부르는 import 가 없는지.
"""
from __future__ import annotations

import ast
import os
import re
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
# 설치본에 넣지 않는 폴더 (테스트·연구·빌드 도구·산출물)
SKIP_DIRS = {"tests", "research", "tools", "build", "dist", "dist1", "dist_installer", "installer", "assets", "data",
             "pub", "scratch", "__pycache__"}
ENTRY = "main"                     # exe 의 시작 스크립트 (모듈 목록에는 __main__ 으로 들어가 이름으로는 안 보인다)


def app_modules(root: Path = ROOT) -> list[str]:
    """설치본에 들어가야 하는 우리 모듈 이름 (점으로 이은 이름). 패키지 자신(__init__)도 포함."""
    out: set[str] = set()
    for p in Path(root).rglob("*.py"):
        rel = p.relative_to(root).parts
        if any(x in SKIP_DIRS or x.startswith(".") for x in rel[:-1]):
            continue
        stem = p.stem
        name = ".".join(rel[:-1] + ((stem,) if stem != "__init__" else ()))
        if name and name != ENTRY:
            out.add(name)
    return sorted(out)


def app_packages(root: Path = ROOT) -> list[str]:
    """맨 위 패키지 이름 (폴더 안에 __init__.py 가 있는 것)."""
    return sorted({m.split(".")[0] for m in app_modules(root) if (Path(root) / m.split(".")[0] / "__init__.py").exists()})


def collected_packages(workflow_text: str) -> set[str]:
    """워크플로의 모든 빌드 명령에 공통으로 들어 있는 --collect-submodules 이름."""
    sets = []
    for block in re.split(r"(?m)^\s*(?:python -m PyInstaller|pyinstaller)\b", workflow_text)[1:]:
        cmd = block.split("\n\n")[0]
        # 명령은 줄 끝 ` 로 이어진다: 이어진 줄만 본다
        lines, keep = [], True
        for ln in cmd.split("\n"):
            if not keep:
                break
            lines.append(ln)
            keep = ln.rstrip().endswith("`")
        sets.append(set(re.findall(r"--collect-submodules\s+([A-Za-z0-9_.]+)", "\n".join(lines))))
    return set.intersection(*sets) if sets else set()


def uses_module_runner(workflow_text: str) -> bool:
    """빌드를 `python -m PyInstaller` 로 부르는가 (`pyinstaller` 명령은 --collect-submodules 가 우리 패키지를 못 찾는다)."""
    return bool(re.search(r"(?m)^\s*python -m PyInstaller\b", workflow_text)) and \
        not re.search(r"(?m)^\s*pyinstaller\b", workflow_text)


def dynamic_imports(root: Path = ROOT) -> list[str]:
    """앱 코드에서 우리 모듈을 글자로 부르는 곳 ("파일:줄 모듈"). 빌드 도구가 못 보는 import 라서 쓰지 않는다."""
    tops = {m.split(".")[0] for m in app_modules(root)} | {ENTRY}
    found = []
    for p in sorted(Path(root).rglob("*.py")):
        rel = p.relative_to(root).parts
        if any(x in SKIP_DIRS or x.startswith(".") for x in rel[:-1]):
            continue
        try:
            tree = ast.parse(p.read_text(encoding="utf-8"))
        except (OSError, SyntaxError):
            continue
        calls = sorted((n for n in ast.walk(tree) if isinstance(n, ast.Call)), key=lambda n: (n.lineno, n.col_offset))
        for node in calls:
            if not node.args:
                continue
            f = node.func
            fname = f.id if isinstance(f, ast.Name) else (f.attr if isinstance(f, ast.Attribute) else "")
            if fname not in ("__import__", "import_module"):
                continue
            a = node.args[0]
            if isinstance(a, ast.Constant) and isinstance(a.value, str) and a.value.split(".")[0] in tops:
                found.append(f"{'/'.join(rel)}:{node.lineno} {a.value}")
    return found


def bundled_modules(exe: str | os.PathLike) -> set[str] | None:
    """exe 안에 들어 있는 파이썬 모듈 이름. 읽을 수 없으면 None (PyInstaller 가 없거나 형식이 바뀜)."""
    try:
        from PyInstaller.archive.readers import CArchiveReader, ZlibArchiveReader
        arc = CArchiveReader(str(exe))
        names = set()
        pyz = [n for n in arc.toc if str(n).lower().endswith(".pyz")]
        if not pyz:
            return None
        with tempfile.TemporaryDirectory() as td:
            for i, n in enumerate(pyz):
                tmp = os.path.join(td, f"{i}.pyz")
                with open(tmp, "wb") as fh:
                    fh.write(arc.extract(n))
                names |= {str(k) for k in ZlibArchiveReader(tmp).toc}
        return names
    except Exception as e:  # noqa: BLE001
        print(f"[bundle_check] exe 를 읽지 못했습니다: {type(e).__name__}: {e}")
        return None


def missing_modules(exe: str | os.PathLike, root: Path = ROOT) -> list[str] | None:
    have = bundled_modules(exe)
    if have is None:
        return None
    return [m for m in app_modules(root) if m not in have]


def missing_static(static_dir: str | os.PathLike, root: Path = ROOT) -> list[str]:
    """저장소의 화면 파일 가운데 설치 폴더에 없는 것."""
    src = Path(root) / "ui" / "static"
    dst = Path(static_dir)
    return sorted(str(p.relative_to(src)).replace("\\", "/") for p in src.rglob("*")
                  if p.is_file() and not (dst / p.relative_to(src)).is_file())


def missing_install_files(dist: str | os.PathLike, version: str = "") -> list[str]:
    """이미 설치된 예전 버전이 새 버전을 깔 때 확인하는 것 가운데 빠진 것 (core/updater.py 의 INSTALL_CHECK_FILES).
    하나라도 빠지면 모든 PC 의 업데이트가 '설치 안 됨'으로 끝나 이전 버전으로 되돌아간다 (쓰는 라이브러리가 파일 위치를 바꿀 때)."""
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    from core.updater import INSTALL_CHECK_FILES, INSTALL_MANIFEST
    d = Path(dist)
    out = [f for f in INSTALL_CHECK_FILES if not d.joinpath(*f.split("\\")).is_file()]
    try:
        txt = (d / INSTALL_MANIFEST).read_text(encoding="utf-8-sig")
    except OSError:
        out.append(INSTALL_MANIFEST)
    else:
        if version and f'"{version}"' not in txt:
            out.append(f"{INSTALL_MANIFEST} 에 버전 {version} 이 적혀 있지 않음")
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
    exe = argv[0]

    def opt(name: str) -> str:
        if name in argv:
            i = argv.index(name)
            return argv[i + 1] if i + 1 < len(argv) else ""
        return ""
    static, dist, version = opt("--static"), opt("--dist"), opt("--version")
    bad = 0
    miss = missing_modules(exe)
    if miss is None:
        print("[bundle_check] 경고: 모듈 목록을 확인하지 못했습니다 (검사를 건너뜀)")
    elif miss:
        bad = 1
        print(f"[bundle_check] exe 에 빠진 모듈 {len(miss)}개: " + ", ".join(miss))
        print("  → 글자로 부르는 import(__import__, import_module)를 쓰지 않았는지, 워크플로의 --collect-submodules 목록을 확인하세요")
    else:
        print(f"[bundle_check] 모듈 {len(app_modules())}개 모두 들어 있음")
    if static:
        ms = missing_static(static)
        if ms:
            bad = 1
            print(f"[bundle_check] 화면 파일 {len(ms)}개가 설치 폴더에 없음: " + ", ".join(ms[:10]))
        else:
            print("[bundle_check] 화면 파일 모두 들어 있음")
    if dist:
        mi = missing_install_files(dist, version)
        if mi:
            bad = 1
            print("[bundle_check] 설치된 예전 버전의 업데이트 확인 조건을 못 채움 (모든 PC 의 업데이트가 되돌아갑니다): " + ", ".join(mi))
        else:
            print("[bundle_check] 업데이트 확인 조건(설치 목록·필수 파일) 충족")
    return bad


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
