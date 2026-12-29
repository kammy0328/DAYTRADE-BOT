"""토스 1분봉의 시각은 그 1분이 '끝난' 시각이다 (12-29 확인).

PC 일지의 실시간 1분봉(09:00:00~09:00:59 체결로 만든 봉 = 09:00)과 토스 분봉을 맞춰 보니, 시·고·저·종이 정확히 같은 봉이
같은 시각에는 1~5%, 1분 뒤 시각에는 95~98% 였다 (국내 6일 5만 봉). 미국도 1분 뒤와 맞고, 지수 분봉도 같다
(일지에 남은 5분봉 이평 24개가 모두 '끝 시각'으로 만든 값과 소수점까지 일치).
예전에는 이것을 '시작 시각'으로 읽어서:
- 감시를 시작할 때 채운 오늘 봉이 1분씩 밀리고, 방금 끝난 1분이 빠졌다 (그 자리에 실시간 봉이 이어짐)
- 09:00 봉이 '개장 전 1분'(거래량 0, 가격은 개장 전 값)이라 시초가·시초 갭·시초 구간을 엉뚱한 값으로 계산했다
- 리플레이의 RVOL 이 이른 시간에 낮게 나왔다 (오늘 5분 ÷ 과거 6분)
앱 안에서는 모두 '시작 시각'으로 쓴다. 캐시 DB 에 이미 쌓인 분봉(수백만 줄)은 토스가 준 시각 그대로 두고, 읽고 쓸 때 바꾼다.
"""
from __future__ import annotations

from datetime import datetime, timedelta

ONE_MIN = timedelta(minutes=1)


def to_start(t: datetime) -> datetime:
    """토스(캐시)의 시각 → 봉이 시작한 시각."""
    return t - ONE_MIN


def to_raw(t: datetime) -> datetime:
    """봉이 시작한 시각 → 토스(캐시)의 시각."""
    return t + ONE_MIN


def iso_to_raw(ts: str) -> str:
    return to_raw(datetime.fromisoformat(ts)).isoformat()


def iso_to_start(ts: str) -> str:
    return to_start(datetime.fromisoformat(ts)).isoformat()
