"""하루 요약: 전략별 오늘 손익·누적 손익을 텔레그램 한 통으로. 평일 국내 장 마감 뒤(16:10) 한 번 보낸다."""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime, time as dtime, timedelta, timezone
from pathlib import Path

log = logging.getLogger("summary")
KST = timezone(timedelta(hours=9))
SEND_AT = dtime(16, 10)
WEEKLY_DAY, WEEKLY_AT = 5, dtime(9, 10)      # 토요일 오전: 금요일 미국장까지 끝난 뒤 한 주 정리
WD = "월화수목금토일"


def _won(v: float) -> str:
    v = round(v)
    return f"{'+' if v > 0 else '-' if v < 0 else ''}{abs(v):,}원"


def _recent(row: dict, today: str) -> float:
    """오늘 손익. 미국 주식은 오늘 새벽에 끝난 장(현지 날짜로 어제)을 오늘 몫으로 본다."""
    if not str(row["key"]).startswith("US"):        # 미국 페이퍼·후보(US_P, US_C)도 같은 날짜 기준
        return float(row.get("today") or 0.0)
    y = (datetime.fromisoformat(today) - timedelta(days=1)).date().isoformat()
    return sum(v for d, v in (row.get("days") or []) if d in (today, y)) or float(row.get("today") or 0.0)


def _pct(v: float | None) -> str:
    return "-" if v is None else f"{v * 100:+.2f}%"


def asset_line(a: dict | None) -> str:
    """전체 자산 한 줄 (입출금 제외 투자 수익)."""
    if not a or not a.get("ready"):
        return ""
    now = (a.get("now") or {}).get("total") or a.get("total")
    out = f"전체 자산 {round(now):,}원 · 시작 이후 투자 {_won(a['gain'])} ({_pct(a['twr'])})"
    if (a.get("dd") or 0) <= -0.01:
        out += f" · 고점 대비 {a['dd'] * 100:.1f}%"
    return out


def compare_line(c: dict | None) -> str:
    """페이퍼 vs 실거래 요약 한 줄."""
    if not c or not c.get("matched") and not c.get("live_only") and not c.get("paper_only"):
        return ""
    parts = [f"같은 거래 {c['matched']}회"]
    if c.get("entry_bps") is not None:
        parts.append(f"매수가 {c['entry_bps']:+.0f}bp")
    if c.get("exit_bps") is not None:
        parts.append(f"매도가 {c['exit_bps']:+.0f}bp")
    if c.get("ret_gap") is not None:
        parts.append(f"거래당 수익률 차이 {c['ret_gap'] * 100:+.2f}%p")
    parts.append(f"실거래만 {c['live_only']} · 페이퍼만 {c['paper_only']}")
    return " · ".join(parts)


def fx_line(f: dict | None) -> str:
    """환율 한 줄: 지금 환율, 달러 자산, 10원당 영향, 기록 이후 환율 손익."""
    if not f or not f.get("now"):
        return ""
    out = [f"환율 {f['now']:,.1f}원"]
    mk = f.get("market")
    if mk:
        out.append(f"20일 평균보다 {mk['gap']:+.1f}원")
    ex = f.get("exp")
    if ex and ex.get("usd", 0) >= 1:
        out.append(f"달러 자산 ${ex['usd']:,.0f} (자산의 {ex['share'] * 100:.0f}%) · 10원당 {round(ex['per10']):,}원")
    if f.get("gain") is not None and abs(f["gain"]) >= 1:
        out.append(f"기록 이후 환율 손익 {_won(f['gain'])}")
    return " · ".join(out)


def tax_line(t: dict | None) -> str:
    if not t or not t.get("trades"):
        return ""
    return (f"미국 양도차익(올해, 봇 실거래) {_won(t['gain'])} · 공제 남음 {round(t['left']):,}원"
            + (f" · 예상 세금 {round(t['tax']):,}원" if t["tax"] > 0 else ""))


def format_weekly(ov: dict, now: datetime) -> str:
    """한 주 정리: 전체 자산 변화, 전략별 손익, 페이퍼 vs 실거래, 미국 양도차익."""
    start = (now - timedelta(days=7)).date().isoformat()
    lines = [f"주간 리포트 {(now - timedelta(days=7)).month}/{(now - timedelta(days=7)).day} ~ {now.month}/{now.day}"]
    a = ov.get("assets") or {}
    days = a.get("days") or []
    if a.get("ready") and days:
        cur = days[-1]
        prev = next((d for d in reversed(days) if d[0] <= start), days[0])
        wk_gain = (cur[1] - cur[2]) - (prev[1] - prev[2])
        wk_flow = cur[2] - prev[2]
        lines.append(f"\n[전체 자산]\n{round(cur[1]):,}원 · 이번 주 투자 {_won(wk_gain)}"
                     + (f" · 입출금 {_won(wk_flow)} (추정)" if abs(wk_flow) >= 1 else ""))
        al = asset_line(a)
        if al:
            lines.append(al)
    for kind, title in (("live", "실거래"), ("paper", "가상 매매")):
        rows = [r for r in ov.get("rows", []) if (r["kind"] == "live") == (kind == "live") and not r.get("hold")]
        got = [(r, sum(v for d, v in (r.get("days") or []) if d > start)) for r in rows]
        got = [(r, v) for r, v in got if abs(v) >= 0.5 or r.get("trades")]
        if not got:
            continue
        lines.append(f"\n[{title} · 이번 주]")
        for r, v in got:
            tag = " (페이퍼)" if r["key"].endswith("_P") else " (후보 페이퍼)" if r["key"].endswith("_C") else ""
            lines.append(f"{r['label']}{tag}: {_won(v)} · 누적 {_won(r.get('cum') or 0)}")
        lines.append(f"합계: {_won(sum(v for _, v in got))}")
    cmp_ = ov.get("compare") or {}
    cl = [(m, compare_line((c or {}).get("week"))) for m, c in cmp_.items()]
    cl = [(m, x) for m, x in cl if x]
    if cl:
        lines.append("\n[페이퍼 vs 실거래 · 이번 주]")
        for m, x in cl:
            lines.append(f"{'국내' if m == 'KR' else '미국'}: {x}")
    cd = [(m, c) for m, c in (ov.get("cand") or {}).items() if c and (c.get("a_n") or c.get("b_n"))]
    if cd:
        lines.append("\n[후보 전략 vs 지금 전략 · 같은 시세 페이퍼]")
        for m, c in cd:
            lines.append(f"{'국내' if m == 'KR' else '미국'}: 후보 {c['label']} {_pct(c['b_ret'])} ({c['b_n']}회) · "
                         f"지금 {c.get('active_label', '')} {_pct(c['a_ret'])} ({c['a_n']}회) · {c['since'][5:]}부터 {c['days']}일")
    rv = (ov.get("review") or {}).get("markets") or {}
    rl = [(m, v) for m, v in rv.items() if v.get("ok")]
    if rl and (ov.get("review") or {}).get("week") == now.date().isoformat():
        lines.append("\n[AI 주간 진단]")
        for m, v in rl:
            lines.append(f"{'국내' if m == 'KR' else '미국'}: {v.get('summary', '')}")
            for c in v.get("candidates") or []:
                lines.append(f"- 시험할 후보: {c['name']} ({c['why']})")
    st = ov.get("stops") or {}
    sl = [(m, (v or {}).get("live") or (v or {}).get("paper")) for m, v in st.items()]
    sl = [(m, x) for m, x in sl if x]
    if sl:
        lines.append("\n[손절 사후 분석 · 최근 30거래일]")
        for m, x in sl:
            lines.append(f"{'국내' if m == 'KR' else '미국'}: 손절 {x['n']}회 중 60분 안에 매수가 회복 {x['recovered']}회 "
                         f"({x['recovered_pct'] * 100:.0f}%)" + (f" · {x['hint']}" if x.get("hint") else ""))
    fl = fx_line(ov.get("fxv"))
    if fl:
        lines.append("\n[환율]\n" + fl)
    tl = tax_line(ov.get("tax"))
    if tl:
        lines.append("\n[세금 참고]\n" + tl + " (참고용, 직접 판 종목 제외)")
    if len(lines) == 1:
        lines.append("이번 주는 기록할 거래가 없었습니다")
    return "\n".join(lines)


def format_summary(ov: dict, now: datetime) -> str:
    today = now.date().isoformat()
    lines = [f"하루 요약 {now.month}/{now.day} ({WD[now.weekday()]})"]
    al = asset_line(ov.get("assets"))
    if al:
        lines.append(al)
    tot = {"live": [0.0, 0.0], "paper": [0.0, 0.0]}
    groups = (("live", "실거래"), ("paper", "가상 매매"))
    for kind, title in groups:
        rows = [r for r in ov.get("rows", []) if (r["kind"] == "live") == (kind == "live") and not r.get("hold")]
        if not rows:
            continue
        lines.append(f"\n[{title}]")
        quiet = 0
        for r in rows:
            td = _recent(r, today)
            tot[kind][0] += td
            tot[kind][1] += r.get("cum") or 0.0
            if kind == "paper" and abs(td) < 1 and not r.get("positions"):
                quiet += 1                          # 가상 매매는 오늘 움직인 것만 한 줄씩 (알림을 짧게)
                continue
            hold = f" · 보유 {r['positions']}" if r.get("positions") else ""
            if r["key"].endswith("_P"):
                hold += " (페이퍼)"
            elif r["key"].endswith("_C"):
                hold += " (후보)"
            cum = f"누적 {_won(r['cum'])} ({r['trades']}회)" if r.get("trades") else "아직 거래 없음"
            fx = " (환율 확인 중)" if r.get("fx_missing") else ""
            lines.append(f"{r['label']}: 오늘 {_won(td)}{hold} · {cum}{fx}")
        if quiet:
            lines.append(f"그 밖 {quiet}개: 오늘 거래 없음")
        lines.append(f"합계: 오늘 {_won(tot[kind][0])} · 누적 {_won(tot[kind][1])}")
    dq = [d for d in (ov.get("dq") or []) if d.get("flags") and d.get("day") in (today, (now - timedelta(days=1)).date().isoformat())]
    if dq:
        lines.append("\n[데이터 품질]")
        for d in dq:
            lines.append(f"{'국내' if d['market'] == 'KR' else '미국'} {d['day'][5:]}: " + " · ".join(d["flags"]))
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
        self.wpath = Path(data_dir) / "weekly_sent.txt"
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

    def weekly_due(self, now: datetime) -> bool:
        if now.weekday() != WEEKLY_DAY or now.time() < WEEKLY_AT:
            return False
        try:
            sent = self.wpath.read_text(encoding="utf-8").strip()
        except OSError:
            sent = ""
        return sent != now.date().isoformat()

    async def weekly_tick(self) -> bool:
        now = self.clock()
        if not self.weekly_due(now):
            return False
        notifier = self.get_notifier()
        if notifier is None:
            return False
        ov = self.get_overview()
        self.wpath.write_text(now.date().isoformat(), encoding="utf-8")
        self.last_weekly = format_weekly(ov, now)
        await notifier.send("WEEKLY", self.last_weekly, 0)
        return True

    async def run(self) -> None:
        while True:
            try:
                await self.weekly_tick()
            except Exception as e:  # noqa: BLE001
                log.warning("주간 리포트 실패: %r", e)
            try:
                await self.tick()
            except Exception as e:  # noqa: BLE001
                log.warning("하루 요약 실패: %r", e)
            await asyncio.sleep(60)
