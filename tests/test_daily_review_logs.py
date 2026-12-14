"""tools/daily_review.py 로그 요약: 가져온 파일의 수정 시각이 모두 같아도 오늘 로그(bot.log)를 읽는다."""
import importlib.util
import os
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _load():
    spec = importlib.util.spec_from_file_location("daily_review", ROOT / "tools" / "daily_review.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_log_summary_reads_current_bot_log_when_mtimes_equal(tmp_path):
    dr = _load()
    (tmp_path / "bot.log.2026-12-10").write_text("2026-12-10 09:00:00,000 INFO    main: a\n", encoding="utf-8")
    (tmp_path / "bot.log.2026-12-11").write_text("2026-12-11 09:00:00,000 INFO    main: b\n", encoding="utf-8")
    (tmp_path / "bot.log.2026-12-12").write_text("2026-12-12 09:00:00,000 INFO    main: c\n", encoding="utf-8")
    (tmp_path / "bot.log").write_text(
        "2026-12-14 07:30:24,703 INFO    main: 업데이트 시작 점검 통과 (v1.1.157)\n", encoding="utf-8")
    for f in tmp_path.iterdir():                       # 원격 기기에서 가져오면 수정 시각이 모두 같아진다
        os.utime(f, (1_000_000, 1_000_000))
    out = {}
    dr.log_summary(tmp_path, out, p=lambda *a: None)
    assert out["log"]["last"] == "2026-12-14 07:30:24"
    assert "1.1.157" in out["log"]["versions"]
