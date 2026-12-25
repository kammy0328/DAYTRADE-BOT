"""빌드 안내 문구 (앱의 '새 버전' 안내와 텔레그램 '지금 업데이트' 알림에 나오는 한 줄).

한 번에 여러 커밋이 올라오면 마지막 커밋 제목만 쓰던 탓에, 고친 내용 대신 기록만 남긴 '매일 점검 …' 제목이 안내로 나갔다
(1.1.171: 코인 경고를 고친 빌드인데 안내는 '매일 점검 2026-12-25: … 알고리즘 변경 없음').
→ 이번에 올라온 커밋 제목 가운데 '매일 점검'으로 시작하지 않는 것을 최근 3개까지 ' / ' 로 잇는다. 없으면 마지막 커밋 제목.

쓰는 곳: .github/workflows/release.yml. 커밋 글은 GitHub 이 주는 이벤트 파일(GITHUB_EVENT_PATH)에서 읽는다 (환경 변수로 넘기면
커밋이 많을 때 Windows 의 변수 길이 한도를 넘을 수 있다). 결과는 파일에 UTF-8 로 쓴다 (표준 출력은 Windows 에서 한글이 깨질 수 있다).
"""
from __future__ import annotations

import json
import os
import sys

LIMIT = 300
ROUTINE = ("매일 점검",)


def _first(msg: str) -> str:
    return (msg or "").strip().split("\n")[0].strip()


def notes(head: str, messages: list | None = None, limit: int = LIMIT) -> str:
    subs: list[str] = []
    for m in messages if isinstance(messages, list) else []:
        s = _first(str(m))
        if s and not s.startswith(ROUTINE) and s not in subs:
            subs.append(s)
    out = " / ".join(subs[-3:]) if subs else _first(head)
    return out[:limit]


def from_event(path: str, head: str = "") -> str:
    """GitHub push 이벤트 파일에서. 파일이 없거나 모양이 다르면 head(마지막 커밋 글)의 제목."""
    try:
        with open(path, encoding="utf-8") as f:
            ev = json.load(f)
    except (OSError, ValueError):
        return notes(head)
    if not isinstance(ev, dict):
        return notes(head)
    msgs = [c.get("message") for c in ev.get("commits") or [] if isinstance(c, dict)]
    return notes(head or str((ev.get("head_commit") or {}).get("message") or ""), msgs)


if __name__ == "__main__":
    text = from_event(os.environ.get("GITHUB_EVENT_PATH", ""), os.environ.get("HEAD_MSG", ""))
    with open(sys.argv[1] if len(sys.argv) > 1 else "notes.txt", "w", encoding="utf-8") as f:
        f.write(text)
