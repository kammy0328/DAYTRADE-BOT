"""빌드 안내 문구: 기록만 남긴 '매일 점검' 커밋 대신 실제로 바뀐 내용의 제목을 쓴다."""
import json
import subprocess
import sys
from pathlib import Path

from tools.build_notes import from_event, notes

ROOT = Path(__file__).resolve().parent.parent


def test_routine_commit_is_skipped_when_a_real_change_came_with_it():
    msgs = ["코인 시세·선물 끊김 경고가 원인 없이 찍히던 문제\n\n본문", "매일 점검 2026-12-25: PC 1.1.168, 알고리즘 변경 없음"]
    assert notes(msgs[-1], msgs) == "코인 시세·선물 끊김 경고가 원인 없이 찍히던 문제"


def test_falls_back_to_head_subject(tmp_path):
    head = "매일 점검 2026-12-26: 지수 표시값 로그 정리\n\n본문"
    assert notes(head, [head]) == "매일 점검 2026-12-26: 지수 표시값 로그 정리"                 # 점검 커밋뿐이면 그 제목
    assert notes("제목 하나\n본문") == "제목 하나" and notes("제목", None) == "제목" and notes("", []) == ""
    bad = tmp_path / "bad.json"
    bad.write_text("{깨짐", encoding="utf-8")
    assert from_event(str(bad), "제목") == "제목" and from_event(str(tmp_path / "none.json"), "제목\n본문") == "제목"
    bad.write_text("[1, 2]", encoding="utf-8")
    assert from_event(str(bad), "제목") == "제목"


def test_joins_last_three_without_repeats_and_caps_length():
    assert notes("라", ["가", "나", "나", "다", "라"]) == "나 / 다 / 라"
    assert len(notes("x" * 900)) == 300


def test_script_reads_event_file_and_writes_utf8(tmp_path):
    ev = tmp_path / "event.json"
    ev.write_text(json.dumps({"head_commit": {"message": "매일 점검 12-26"},
                              "commits": [{"message": "장기 모으기 안내 수정\n\n본문"}, {"message": "매일 점검 12-26"}]},
                             ensure_ascii=False), encoding="utf-8")
    out = tmp_path / "notes.txt"
    import os
    env = {**os.environ, "GITHUB_EVENT_PATH": str(ev), "HEAD_MSG": "매일 점검 12-26"}
    subprocess.run([sys.executable, str(ROOT / "tools" / "build_notes.py"), str(out)], check=True, env=env)
    assert out.read_text(encoding="utf-8") == "장기 모으기 안내 수정"
    assert from_event(str(ev)) == "장기 모으기 안내 수정"                                       # HEAD_MSG 없이도
