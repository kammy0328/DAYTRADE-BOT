"""텔레그램 알림.

.env: TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID
- @BotFather 로 봇 생성 → 토큰 발급
- 봇에게 아무 메시지나 보낸 뒤 https://api.telegram.org/bot<TOKEN>/getUpdates 에서 chat.id 확인
"""
from __future__ import annotations

import asyncio
import html
import logging
import re
import time

import aiohttp

from core.tasks import spawn

log = logging.getLogger("telegram")

# 알림 종류별 머리 아이콘 (휴대폰 알림 목록에서 한눈에 구분되게)
ICON = {
    "SUMMARY": "📊", "WEEKLY": "🗓", "BRIEF": "🔔", "REPORT": "📋", "COMPARE": "🔍",
    "ALLOC": "💰", "ASSET": "📉", "SAVE": "🌱", "ARM": "▶️", "HALT": "⏸",
    "KILL_SWITCH": "🛑", "FLAT": "🧹", "TEST": "🧪", "MISSED": "⏳", "FILL_GAP": "⚖️", "FILL": "💱", "SAVE_CASH": "💳", "PAPER": "🧪", "PAPER_READY": "🚦", "LANE": "🚀", "GUARD": "🚦", "UPDATE": "🆕",
    # 경고: 종류마다 다른 그림 (예전엔 모두 ⚠️ 라 휴대폰 알림 목록에서 구분이 안 됨)
    "IP_BLOCKED": "🚫", "IP_OK": "✅", "TOKEN": "🔑", "WS_DOWN": "📡", "CLOCK": "⏰", "SAFE_MODE": "🛡", "REJECT_PAUSE": "⛔",
    "SELFCHECK": "🧰", "WAKE": "💤", "ODD_FILL": "❓", "STALL": "🐢", "EXPLORE": "🔬",
}
# 꼬리표·소제목 그림 (시장·구역을 한눈에)
WHO_ICON = {"국내": "🇰🇷", "미국": "🇺🇸", "코인": "🪙", "장기": "🌱"}
SEC_ICON = {"실거래": "💵", "가상 매매": "🧪", "장기 모으기": "🌱", "데이터 품질": "🩺", "전체 자산": "🏦", "환율": "💱",
            "세금 참고": "🧾", "AI 주간 진단": "🤖", "손절 사후 분석": "🔎"}
_SIGNED = re.compile(r"(오늘|합계: 오늘|이번 주 투자|투자) ([+-])[\d,]+원")
WARN = {"IP_BLOCKED", "TOKEN", "WS_DOWN", "CLOCK", "SAFE_MODE", "REJECT_PAUSE", "SELFCHECK", "WAKE", "ODD_FILL", "STALL"}
# 기본은 꼭 필요한 것만: 하루 요약(16:10)·주간 리포트·실거래 전환·자금 이동·장애 경고·사용자 명령 응답.
# 아래 종류는 '자세한 알림'을 켰을 때만 (12-09: 알림이 너무 많고 복잡하다는 요청)
DETAIL_ONLY = {"MISSED", "COMPARE", "REPORT", "BRIEF", "WAKE"}
_LABEL = re.compile(r"^\[(국내|미국|코인|장기)[^\]]*\]\s*")


def render(kind: str, text: str, mode: str, market_label: str = "") -> str:
    """텔레그램 HTML 로 다듬기: 첫 줄은 아이콘 + 굵은 제목, 그 아래 작은 꼬리표(시장 · 모드),
    본문의 [구역] 은 굵은 소제목, '- ' 는 '• ', '합계' 줄은 굵게. 내용(숫자·문구)은 그대로 둔다."""
    tag = {"live": "실거래", "paper": "페이퍼", "demo": "데모"}.get(mode, mode)
    lines = (text or "").strip().split("\n")
    head = lines[0] if lines else ""
    m = _LABEL.match(head)
    who = market_label
    if m:                                         # "[국내] 개장 10분 전 브리핑" → 제목 "개장 10분 전 브리핑", 꼬리표 "국내"
        who = who or m.group(1)
        head = head[m.end():]
    if head.startswith("[") and "]" in head[:12]:  # "[후보] ..." 같은 앞 꼬리표
        k = head.index("]")
        tag = f"{head[1:k]} · {tag}"
        head = head[k + 1:].strip()
    if len(lines) <= 1 and len(head) > 36:        # 한 줄짜리 긴 알림은 제목과 설명으로 나눈다
        for sep in (": ", ". ", " (", " · "):
            i = head.find(sep)
            if 6 <= i <= 40:
                rest = head[i + len(sep):] if sep != " (" else "(" + head[i + 2:]
                head, lines = head[:i], [head[:i], rest]
                break
    icon = ICON.get(kind) or ("⚠️" if kind in WARN else "•")
    w_icon = next((v for k, v in WHO_ICON.items() if who and who.startswith(k)), "")
    out = [f"{icon} <b>{html.escape(head)}</b>",
           f"<i>{w_icon + ' ' if w_icon else ''}단타봇 · {html.escape(' · '.join(x for x in (who, tag) if x))}</i>"]
    body = lines[1:]
    if body:
        out.append("")
    for ln in body:
        e = html.escape(ln)
        m2 = _SIGNED.search(ln)
        mark = ("🟢 " if m2.group(2) == "+" else "🔴 ") if m2 else ""        # 번 줄·잃은 줄을 색으로
        if re.fullmatch(r"\[[^\]]{1,30}\]", ln.strip()):
            name = ln.strip()[1:-1]
            si = next((v for k, v in SEC_ICON.items() if name.startswith(k)), "▍")
            out.append(f"<b>{si}{'' if si == '▍' else ' '}{html.escape(name)}</b>")
        elif ln.startswith("- "):
            out.append("• " + e[2:])
        elif ln.startswith("합계"):
            out.append(f"{mark}<b>{e}</b>")
        elif mark:
            out.append(mark + e)
        elif re.match(r"^[^:\s<>&][^:<>&]{0,11}: ", ln):         # "전략: ..." → 굵은 이름 + 내용
            k, v = ln.split(": ", 1)
            out.append(f"<b>{html.escape(k)}</b>  {html.escape(v)}")
        else:
            out.append(e)
    return "\n".join(out)


class Notifier:
    def __init__(self, settings, mode: str, market_label: str = ""):
        self.market_label = market_label
        self.token = settings.secrets.telegram_bot_token
        self.chat_id = settings.secrets.telegram_chat_id
        self.enabled = bool(settings.notify.telegram_enabled and self.token and self.chat_id)
        self.mode = mode
        self.detail = bool(getattr(settings.notify, "detail", False))
        self._last: dict[str, float] = {}
        self._session: aiohttp.ClientSession | None = None
        self.sent: list[str] = []  # 최근 발송(테스트/UI 확인용)

    async def close(self) -> None:
        if self._session:
            await self._session.close()

    async def send(self, kind: str, text: str, throttle_s: float = 30.0) -> bool:
        if kind in DETAIL_ONLY and not self.detail:
            log.debug("(자세한 알림 꺼짐) %s %s", kind, text[:80])
            return False
        from notify.mute import keyboard, muted
        if muted(kind):                                  # 사용자가 '그만 받기'를 누른 종류 (앱 설정에서 다시 켬)
            log.debug("(받지 않는 알림) %s %s", kind, text[:80])
            return False
        now = time.monotonic()
        if throttle_s and now - self._last.get(kind, -1e9) < throttle_s:
            return False
        self._last[kind] = now
        tag = {"live": "실거래", "paper": "페이퍼", "demo": "데모"}.get(self.mode, self.mode)
        msg = f"[단타봇 {self.market_label + ' ' if self.market_label else ''}{tag}] {text}"
        rich = render(kind, text, self.mode, self.market_label)
        self.sent.append(msg)
        self.sent = self.sent[-50:]
        if not self.enabled:
            if not getattr(self, "quiet", False):
                log.info("(텔레그램 미설정) %s", msg)
            return False
        if self._session is None:
            self._session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=8))
        try:
            url = f"https://api.telegram.org/bot{self.token}/sendMessage"
            body = {"chat_id": self.chat_id, "text": rich, "parse_mode": "HTML", "disable_web_page_preview": True}
            kb = keyboard(kind)
            if kb:
                body["reply_markup"] = kb
            async with self._session.post(url, json=body) as r:
                if r.status == 200:
                    return True
                if r.status != 400:
                    log.warning("텔레그램 전송 실패 %s", r.status)
                    return False
            # 서식 오류(400)면 서식 없이 한 번 더
            async with self._session.post(url, json={"chat_id": self.chat_id, "text": msg,
                                                     "disable_web_page_preview": True,
                                                     **({"reply_markup": kb} if kb else {})}) as r:
                if r.status != 200:
                    log.warning("텔레그램 전송 실패 %s", r.status)
                    return False
                return True
        except (aiohttp.ClientError, asyncio.TimeoutError) as e:
            log.warning("텔레그램 전송 오류 %r", e)
            return False

    def fire(self, kind: str, text: str, throttle_s: float = 30.0) -> None:
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return                                   # 루프 밖(테스트·종료 중)에서는 보내지 않는다
        spawn(self.send(kind, text, throttle_s))     # 끝날 때까지 붙잡아 둔다 (core/tasks.py)
