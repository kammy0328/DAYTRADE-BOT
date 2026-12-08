"""하루 요약: 전략별 오늘 손익·누적 손익을 텔레그램 한 통으로. 평일 국내 장 마감 뒤(16:10) 한 번 보낸다."""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime, time as dtime, timedelta, timezone
from pathlib import Path

log = logging.getLogger("summary")
KST = timezone(timedelta(hours=9))
SEND_AT = dtime(16, 10)
WD = "월화수목금토일"


def _won(v: float) -> str:
    v = round(v)
    return f"{'+' if v > 0 else '-' if v < 0 else ''}{abs(v):,}원"


def _recent(row: dict, today: str) -> float:
    """오늘 손익. 미국 주식은 오늘 새벽에 끝난 장(현지 날짜로 어제)을 오늘 몫으로 본다."""
    if row["key"] != "US":
        return float(row.get("today") or 0.0)
    y = (datetime.fromisoformat(today) - timedelta(days=1)).date().isoformat()
    return sum(v for d, v in (row.get("days") or []) if d in (today, y)) or float(row.get("today") or 0.0)


def format_summary(ov: dict, now: datetime) -> str:
    today = now.date().isoformat()
    lines = [f"하루 요약 {now.month}/{now.day} ({WD[now.weekday()]})"]
    tot = {"live": [0.0, 0.0], "paper": [0.0, 0.0]}
    groups = (("live", "실거래"), ("paper", "가상 매매"))
    for kind, title in groups:
        rows = [r for r in ov.get("rows", []) if (r["kind"] == "live") == (kind == "live") and not r.get("hold")]
        if not rows:
            continue
        lines.append(f"\n[{title}]")
        for r in rows:
            td = _recent(r, today)
            tot[kind][0] += td
            tot[kind][1] += r.get("cum") or 0.0
            hold = f" · 보유 {r['positions']}" if r.get("positions") else ""
            cum = f"누적 {_won(r['cum'])} ({r['trades']}회)" if r.get("trades") else "아직 거래 없음"
            fx = " (환율 확인 중)" if r.get("fx_missing") else ""
            lines.append(f"{r['label']}: 오늘 {_won(td)}{hold} · {cum}{fx}")
        lines.append(f"합계: 오늘 {_won(tot[kind][0])} · 누적 {_won(tot[kind][1])}")
    hold = [r for r in ov.get("rows", []) if r.get("hold") and (r.get("running") or r.get("positions"))]
    if hold:
        lines.append("\n[장기 모으기]")
        for r in hold:
            tag = "" if r["kind"] == "live" else " (가상)"
            lines.append(f"{r['label']}{tag}: {r.get('pos_text') or '아직 없음'} · 평가 손익 {_won(r['cum'])}")
    if len(lines) == 1:
        lines.append("실행 중인 전략이 없습니다")
    return "\n".join(lines)


class DailySummary:
    """보낸 날짜를 파일에 적어 두어 하루 한 번만 보낸다 (재시작해도 중복 없음)."""

    def __init__(self, data_dir: Path, get_overview, get_notifier, clock=lambda: datetime.now(KST)):
        self.path = Path(data_dir) / "summary_sent.txt"
        self.get_overview, self.get_notifier, self.clock = get_overview, get_notifier, clock
        self.last_text = ""
        self.alloc = None                     # execution.allocation.Allocator (있으면 제안을 덧붙임)

    def _sent(self) -> str:
        try:
            return self.path.read_text(encoding="utf-8").strip()
        except OSError:
            return ""

    def due(self, now: datetime) -> bool:
        return now.time() >= SEND_AT and self._sent() != now.date().isoformat()

    async def tick(self) -> bool:
        now = self.clock()
        if not self.due(now):
            return False
        ov = self.get_overview()
        rows = ov.get("rows", [])
        if not rows:
            return False
        quiet = now.weekday() >= 5 and not any(abs(r.get("today") or 0) > 0.5 or r.get("positions") for r in rows)
        notifier = self.get_notifier()
        if notifier is None:
            return False
        self.path.write_text(now.date().isoformat(), encoding="utf-8")
        if quiet:                                   # 주말에 아무 일도 없으면 보내지 않는다
            return False
        self.last_text = format_summary(ov, now)
        items = (self.alloc.items if self.alloc is not None else [])
        if items:
            self.last_text += "\n\n[자금 배분 제안]\n" + "\n".join(f"- {i['title']}" for i in items)
        await notifier.send("SUMMARY", self.last_text, 0)
        return True

    async def run(self) -> None:
        while True:
            try:
                await self.tick()
            except Exception as e:  # noqa: BLE001
                log.warning("하루 요약 실패: %r", e)
            await asyncio.sleep(60)
