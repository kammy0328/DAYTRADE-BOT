from datetime import datetime, timedelta, timezone

from notify.daily_summary import DailySummary, format_summary

KST = timezone(timedelta(hours=9))
OV = {"rows": [
    {"key": "KR", "label": "국내 주식", "kind": "live", "today": 12300.0, "cum": 45000.0, "trades": 8, "positions": 1, "days": []},
    {"key": "US", "label": "미국 주식", "kind": "live", "today": 0.0, "cum": -1000.0, "trades": 2, "positions": 0,
     "days": [["2026-12-07", 500.0], ["2026-12-08", -3200.0]]},
    {"key": "KIMP", "label": "코인 김프 헤지", "kind": "paper", "today": 0.0, "cum": 0.0, "trades": 0, "positions": 0, "days": []},
    {"key": "SAVE", "label": "모으기 · KODEX 200", "kind": "live", "hold": True, "running": True, "today": 0.0, "cum": 2100.0, "trades": 3, "positions": 1,
     "pos_text": "3주 · 넣은 돈 174,000원", "days": []},
]}


class Note:
    mode = "live"

    def __init__(self):
        self.sent = []

    async def send(self, kind, text, throttle_s=30.0):
        self.sent.append((kind, text))
        return True


def test_format_groups_live_and_paper_and_counts_last_us_session():
    t = format_summary(OV, datetime(2026, 12, 9, 16, 10, tzinfo=KST))
    assert t.startswith("하루 요약 12/9 (수)")
    assert "국내 주식: 오늘 +12,300원 · 보유 1 · 누적 +45,000원 (8회)" in t
    assert "미국 주식: 오늘 -3,200원 · 누적 -1,000원 (2회)" in t          # 새벽에 끝난 미국 장(12/8)이 오늘 몫
    assert "모으기 · KODEX 200: 3주 · 넣은 돈 174,000원 · 평가 손익 +2,100원" in t
    assert "합계: 오늘 +9,100원 · 누적 +44,000원" in t                    # 장기 모으기 평가 손익은 단타 합계에 넣지 않는다
    assert t.index("[장기 모으기]") > t.index("[가상 매매]")
    assert "[가상 매매]" in t and "그 밖 1개: 오늘 거래 없음" in t and "김프" not in t     # 오늘 안 움직인 가상 매매는 한 줄로


async def test_sends_once_per_day_after_1610(tmp_path):
    now = [datetime(2026, 12, 9, 15, 0, tzinfo=KST)]
    n = Note()
    s = DailySummary(tmp_path, lambda: OV, lambda: n, clock=lambda: now[0])
    assert not await s.tick() and not n.sent                     # 16:10 전
    now[0] = now[0].replace(hour=16, minute=11)
    assert await s.tick() and len(n.sent) == 1 and n.sent[0][0] == "SUMMARY"
    assert not await s.tick() and len(n.sent) == 1               # 같은 날 다시 안 보냄 (재시작해도 파일로 기억)
    s2 = DailySummary(tmp_path, lambda: OV, lambda: n, clock=lambda: now[0])
    assert not await s2.tick()
    now[0] += timedelta(days=1)
    assert await s2.tick() and len(n.sent) == 2


async def test_quiet_weekend_and_demo_send_nothing(tmp_path):
    quiet = {"rows": [{"key": "KR", "label": "국내 주식", "kind": "paper", "today": 0.0, "cum": 0.0, "trades": 0, "positions": 0, "days": []}]}
    n = Note()
    sat = datetime(2026, 12, 12, 17, 0, tzinfo=KST)
    assert not await DailySummary(tmp_path, lambda: quiet, lambda: n, clock=lambda: sat).tick() and not n.sent
    assert not await DailySummary(tmp_path / "x", lambda: OV, lambda: None, clock=lambda: sat).tick()      # 데모: 알림 없음
