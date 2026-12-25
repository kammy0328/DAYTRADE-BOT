"""실패를 DEBUG 로만 남기던 곳: 처음 한 번은 경고로 남긴다 (12-25, core/repeat_log.first_warn).

12-25: '찌꺼기 정리'가 설치본에서 2주 동안 매번 실패했는데 기록 파일(INFO 부터 남음)에는 아무것도 없었다."""
import ast
import logging
from pathlib import Path

from core import repeat_log
from core.repeat_log import first_warn

ROOT = Path(__file__).resolve().parent.parent


def _fail(lg, msg, *args, **kw):
    try:
        raise ModuleNotFoundError("No module named 'core.cleanup'")
    except Exception:  # noqa: BLE001
        return first_warn(lg, msg, *args, **kw)


def test_first_failure_is_a_warning_with_the_error(caplog):
    repeat_log._FIRST.clear()
    lg = logging.getLogger("t.first")
    with caplog.at_level(logging.DEBUG, logger="t.first"):
        assert _fail(lg, "찌꺼기 정리 실패") is True
        assert _fail(lg, "찌꺼기 정리 실패") is False
    recs = [r for r in caplog.records if r.name == "t.first"]
    assert [r.levelno for r in recs] == [logging.WARNING, logging.DEBUG]
    assert "하루에 한 번" in recs[0].getMessage() and recs[0].exc_info and "core.cleanup" in str(recs[0].exc_info[1])


def test_warns_again_after_a_day_and_keys_are_separate(caplog):
    repeat_log._FIRST.clear()
    lg = logging.getLogger("t.first2")
    t = {"v": 100.0}
    with caplog.at_level(logging.DEBUG, logger="t.first2"):
        assert _fail(lg, "가 실패 %s", "KR", now=lambda: t["v"]) is True
        assert _fail(lg, "가 실패 %s", "US", now=lambda: t["v"]) is False       # 같은 자리(글)면 값이 달라도 한 번
        assert _fail(lg, "나 실패", now=lambda: t["v"]) is True                  # 다른 자리는 따로
        t["v"] += repeat_log.FIRST_EVERY_S - 1
        assert _fail(lg, "가 실패 %s", "KR", now=lambda: t["v"]) is False
        t["v"] += 2
        assert _fail(lg, "가 실패 %s", "KR", now=lambda: t["v"]) is True
    assert "가 실패 KR" in caplog.records[0].getMessage()


def test_no_debug_only_failure_logs_in_app_code():
    """앱 코드에서 예외를 DEBUG 로만 남기는 곳은 없어야 한다 (first_warn 이나 warning 으로).
    예외: 따로 도는 감시 스레드 자신의 오류 (경고를 남기는 쪽이 고장 나면 되풀이될 수 있어 DEBUG 로 둔다)."""
    allow = {("core/loop_watch.py", "루프 감시 오류"), ("core/show_signal.py", "표시 확인 실패")}
    bad = []
    skip = {"tests", "research", "tools", "build", "dist", "installer", "assets", "data", "__pycache__"}
    for p in sorted(ROOT.rglob("*.py")):
        rel = p.relative_to(ROOT).parts
        if any(x in skip or x.startswith(".") for x in rel[:-1]) or rel == ("core", "repeat_log.py"):
            continue                                        # repeat_log 는 first_warn 자신 (두 번째부터 DEBUG 로 남기는 곳)
        tree = ast.parse(p.read_text(encoding="utf-8"))
        for n in ast.walk(tree):
            if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr == "debug" \
                    and any(k.arg == "exc_info" for k in n.keywords):
                msg = n.args[0].value if n.args and isinstance(n.args[0], ast.Constant) else ""
                if ("/".join(rel), msg) not in allow:
                    bad.append(f"{'/'.join(rel)}:{n.lineno} {msg}")
    assert bad == []
