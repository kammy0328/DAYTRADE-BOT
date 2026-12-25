"""텔레그램 원격 조작: 폰에서 킬스위치·포지션 종료·상태 확인.

- 금고에 저장한 chat id 에서 온 메시지만 받는다. 다른 사람이 봇을 찾아 말을 걸어도 무시.
- 프로그램이 꺼져 있는 동안 쌓인 명령은 버린다 (켜자마자 예전 /close 가 실행되는 사고 방지).
- /close 는 60초 안에 /confirm 을 한 번 더 보내야 실행된다.

명령: /status /kill /unkill /close /confirm /help
"""
from __future__ import annotations

import asyncio
import logging
import re
import time
import uuid

import aiohttp

from core.tasks import spawn

log = logging.getLogger("telegram.control")

_SELL_WORD = re.compile(r"(매도|팔아|팔자|팔래|팔기|팔어|정리해|청산|손절해|익절해|sell)", re.I)
# 매도 말이 들어 있어도 시키는 말이 아닌 것: 질문, 하지 말라는 말, 지난 일·내역을 묻는 말 (12-25: '오늘 매도한 거 뭐야',
# '매도 내역 보여줘', '제주항공 매도하지마' 가 매도 요청으로 읽혀 '보유 종목에서 찾지 못했습니다'라고 답했다)
_NOT_SELL = re.compile(r"(\?|왜|할까|될까|어때|안\s|않|하지\s*마|지\s*마|말아|말고|마라|취소|뭐|언제|어디|얼마|어떻게|어떡|"
                       r"내역|기록|이유|보여|알려|매도\s*(한|했|된|됐|하면|할\s)|팔았|팔린|팔렸|팔면|팔아야|해야|하나$|일까|나요$|냐$)")

_TAIL = r"(?:해버려|해줘요|해줘|해주세요|해줄래|해주라|해요|해라|하자|해|버려|버리자|치워|줘요|줘|줄래|주라|주세요|요)?"
_SELL_TOK = re.compile(rf"^(?:매도|팔아|팔자|팔래|팔기|팔어|정리|청산|손절|익절|sell){_TAIL}$", re.I)
# 이름에 붙여 쓴 말 ('제주항공매도', '전부매도', '반팔아'). 영어 sell 과 '정리·손절·익절' 단독은 붙은 말로 보지 않는다 (Russell 같은 이름)
_SELL_GLUED = re.compile(rf"(?:매도|팔아|팔자|팔래|팔기|팔어|청산|정리해|손절해|익절해){_TAIL}$")
_ALL_TOK = {"전부", "전량", "모두", "다", "싹", "전체", "몽땅"}
_HALF_TOK = {"절반", "절반만", "반", "반만"}
_FILL_TOK = {"좀", "만", "지금", "시장가로", "시장가", "바로", "빨리", "해", "해줘", "줘", "주세요", "오늘", "이제", "그냥", "일단", "당장", "얼른", "제발"}
_PCT = re.compile(r"(?<![\d.])(\d+(?:\.\d+)?)\s*(?:%|퍼센트|프로)(?:만|만큼)?(?=\s)")
_SLASH = re.compile(r"(?<![\d/.])([1-9])\s*/\s*([1-9])(?![\d/.])")
_BUNUI = re.compile(r"(?<!\d)([1-9])\s*분의\s*([1-9])(?!\d)")
_SHARES = re.compile(r"(?<![\d.])(\d+(?:\.\d+)?)\s*주(?:만|만큼|씩)?(?=\s)")


def is_sell_text(text: str) -> bool:
    """'제주항공 절반 매도' 처럼 매도를 시키는 말인가. 질문·하지 말라는 말·지난 일을 묻는 말은 묻기로 보낸다."""
    t = text.strip()
    if len(t) > 60 or _NOT_SELL.search(t):
        return False
    return bool(_SELL_WORD.search(t))


def parse_sell(text: str) -> tuple[str, float | None, int | None]:
    """→ (종목 이름 부분, 비율 0~1, 주 수). 비율·주 수가 없으면 (이름, None, None).

    12-25: 낱말 단위로 읽는다. 예전에는 '만·해·줘·모두' 같은 글자를 어디서든 지워 '모두투어 매도'가 '투어 전부 매도'로,
    'HL만도'가 'HL 도'로, 'Russell'이 'Rus'로 읽혔다. 숫자도 '0.5주'를 5주로, '12/25'를 2/2(전부)로 읽었다.
    소수점 주 수·0주·1 이상인 분수는 양을 모르는 것으로 두어, 얼마나 팔지 고르는 버튼이 나가게 한다."""
    t = " " + " ".join(text.split()) + " "
    frac: float | None = None
    qty: int | None = None
    m = _PCT.search(t)
    if m:
        frac = max(0.0, min(1.0, float(m.group(1)) / 100))
    t = _PCT.sub(" ", t)
    m = _SLASH.search(t)
    if m and frac is None and int(m.group(1)) < int(m.group(2)):
        frac = int(m.group(1)) / int(m.group(2))
    t = _SLASH.sub(" ", t)
    m = _BUNUI.search(t)
    if m and frac is None and int(m.group(2)) < int(m.group(1)):
        frac = int(m.group(2)) / int(m.group(1))
    t = _BUNUI.sub(" ", t)
    m = _SHARES.search(t)
    shares = m.group(1) if m else None
    t = _SHARES.sub(" ", t)
    half = whole = False
    name: list[str] = []
    for tok in t.split():
        if _SELL_TOK.match(tok):
            continue
        g = _SELL_GLUED.search(tok)
        if g and g.start() > 0:
            tok = tok[:g.start()]
        if tok in _HALF_TOK:
            half = True
        elif tok in _ALL_TOK:
            whole = True
        elif tok not in _FILL_TOK:
            name.append(tok)
    if frac is None:
        frac = 0.5 if half else 1.0 if whole else None
    if frac is None and shares is not None and "." not in shares and int(shares) > 0:
        qty = int(shares)
    return " ".join(name), frac, qty

MENU_KB = {"inline_keyboard": [
    [{"text": "📊 상태", "callback_data": "menu:status"}, {"text": "💼 내 주식", "callback_data": "menu:my"}],
    [{"text": "🌱 장기 모으기", "callback_data": "menu:save"}, {"text": "🧪 가상매매 성적", "callback_data": "menu:paper"}],
    [{"text": "🔔 알림 설정", "callback_data": "menu:alerts"}, {"text": "🆕 업데이트 확인", "callback_data": "menu:update"}]]}

HELP = ("단타봇 원격 조작\n"
        "/menu 버튼 메뉴 (상태·내 주식·장기 모으기·가상매매 성적·알림 설정·업데이트 확인)\n"
        "/update 새 버전 확인 (있으면 '지금 업데이트' 버튼이 옵니다. PC 앞에 없어도 설치됩니다)\n"
        "/save 5000 장기 모으기 하루 금액을 직접 정하기 (/save auto 는 다시 자동)\n"
        "/status 오늘 손익·보유 종목·상태\n"
        "/stop 자동 매매 정지 (국내·미국 신규 매수 중단)\n"
        "/go 자동 매매 시작\n"
        "/close 보유 포지션 전부 시장가 종료 (60초 안에 /confirm 필요)\n"
        "/my 토스에서 직접 산 내 주식 수익률 (손절선 아래·익절선 위·하루 급등이면 매도 확인 버튼이 옵니다)\n"
        "/hide 종목 내 주식을 목록·알림에서 빼기 (/unhide 종목 다시 보이기)\n"
        "매도: '제주항공 절반 매도', '손오공 30% 팔아', '삼성전자 10주 매도', '인버스 전부 청산' 처럼 보내면 확인 버튼이 옵니다\n"
        "그 밖의 글은 봇에게 묻기로 답합니다 (예: 지금 왜 안 사?). /new 대화 새로 시작")


class TelegramControl:
    def __init__(self, token: str, chat_id: str, engines: dict, session_factory=None, api_base: str | None = None):
        self.token = token
        self.chat_id = str(chat_id).strip()
        self.engines = engines
        self.on_ask = None            # async (q, clear) -> dict: 명령이 아닌 글은 '봇에게 묻기'로 (Runner 가 설정)
        self.on_sell = None           # async (text) -> str | None: '제주항공 절반 매도' 같은 글 → 확인 버튼 (Runner 가 설정)
        self.on_hide = None           # async (name, hide) -> str: /hide 종목 · /unhide 종목
        self.on_paper = None          # () -> str: 가상매매 성적 (메뉴)
        self.on_update = None         # async () -> str: /update · 메뉴 '업데이트 확인' (새 버전이면 버튼을 따로 보내고 '' 를 돌려줌)
        self.on_save = None           # async (arg) -> str: /save 5000 · /save auto (장기 모으기 하루 금액, 확인 버튼을 따로 보내면 '')
        self.base = api_base or f"https://api.telegram.org/bot{token}"
        self._sf = session_factory or (lambda: aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=40)))
        self._session: aiohttp.ClientSession | None = None
        self._offset: int | None = None
        self._close_until = 0.0
        self._started = time.time()
        self._task: asyncio.Task | None = None
        self.enabled = bool(token and self.chat_id)
        # 제안 수락·거절 버튼: id → {"accept": async () -> str, "decline": async () -> str, "until": 만료, "armed": 확인 대기}
        self._props: dict[str, dict] = {}
        self.resolver = None          # key -> (accept, decline, decline_label) | None: 재시작 뒤 눌린 버튼도 지금 제안으로 실행

    # ------------------------------------------------------------------ 수명
    def start(self) -> None:
        if self.enabled and self._task is None:
            self._task = asyncio.create_task(self._loop(), name="telegram-control")

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):
                pass
        if self._session:
            await self._session.close()

    async def _api(self, method: str, **params):
        if self._session is None:
            self._session = self._sf()
        async with self._session.post(f"{self.base}/{method}", json=params) as r:
            body = await r.json(content_type=None)
            if not body.get("ok"):
                raise RuntimeError(f"telegram {method}: {body.get('description')}")
            return body.get("result")

    async def reply(self, text: str, markup: dict | None = None) -> None:
        for i in range(2):                    # 일시적인 네트워크 지연(12-09 TimeoutError)이면 한 번 더
            try:
                await self._api("sendMessage", chat_id=self.chat_id, text=text, disable_web_page_preview=True,
                                **({"reply_markup": markup} if markup else {}))
                return
            except Exception as e:  # noqa: BLE001
                if i:
                    log.warning("텔레그램 답장 실패 %r", e)
                else:
                    await asyncio.sleep(2)

    async def _skip_backlog(self) -> None:
        """꺼져 있던 동안 쌓인 업데이트는 실행하지 않고 건너뛴다."""
        res = await self._api("getUpdates", offset=-1, timeout=0)
        self._offset = (res[-1]["update_id"] + 1) if res else None

    async def _loop(self) -> None:
        backoff = 2.0
        fails = 0
        while True:
            try:
                if self._offset is None:
                    await self._skip_backlog()
                    if self._offset is None:
                        self._offset = 0
                upd = await self._api("getUpdates", offset=self._offset, timeout=25,
                                      allowed_updates=["message", "callback_query"])
                backoff = 2.0
                fails = 0
                for u in upd or []:
                    self._offset = u["update_id"] + 1
                    if u.get("callback_query"):
                        await self.handle_button(u["callback_query"])
                    else:
                        await self.handle(u.get("message") or {})
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001 — 네트워크 끊김 등: 잠깐 쉬고 다시
                # 12-25: 한두 번은 흔한 일(긴 대기 중 연결 끊김)이라 조용히 다시 받는다. 12-24 하루 35번이 경고로 찍혔다
                # → 연달아 3번째부터만 경고 (그때는 정말 텔레그램 명령·버튼이 안 먹는 상태)
                fails += 1
                if fails >= 3:
                    log.warning("텔레그램 수신 오류 %r (%d번 연속, 명령·버튼 응답이 늦을 수 있음)", e, fails)
                else:
                    log.info("텔레그램 수신이 잠깐 끊겨 다시 받습니다 (%r)", e)
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 60.0)

    # ------------------------------------------------------------------ 제안 버튼 (수락·거절)
    @staticmethod
    def _kb(pid: str, armed: bool = False, decline_label: str = "거절", accept_label: str = "수락",
            extra_label: str = "", armed_kind: str = "y") -> dict:
        if armed:
            lab = extra_label if armed_kind == "z" else accept_label
            return {"inline_keyboard": [[{"text": f"✅ 정말 {lab}", "callback_data": f"{armed_kind}:{pid}"},
                                         {"text": "취소", "callback_data": f"c:{pid}"}]]}
        row = [{"text": accept_label, "callback_data": f"a:{pid}"}]
        if extra_label:                                   # 예: 전부 매도 · 절반 매도 · 계속 보유
            row.append({"text": extra_label, "callback_data": f"x:{pid}"})
        row.append({"text": decline_label, "callback_data": f"d:{pid}"})
        return {"inline_keyboard": [row]}

    def _kb_of(self, pid: str, p: dict) -> dict:
        return self._kb(pid, decline_label=p["dl"], accept_label=p.get("al", "수락"), extra_label=p.get("el", ""))

    async def propose(self, text: str, accept, decline, decline_label: str = "거절", ttl_s: float = 86400,
                      key: str | None = None, accept_label: str = "수락", extra=None, extra_label: str = "") -> str | None:
        """수락·거절 버튼이 붙은 제안. accept/decline 은 결과 문구를 돌려주는 async 함수. 수락은 한 번 더 눌러야 실행.
        key 를 주면 버튼에 담아, 프로그램을 다시 켠 뒤 눌러도 resolver 로 지금 제안을 찾아 실행한다."""
        if not self.enabled:
            return None
        pid = (f"k{key}"[:50] if key else uuid.uuid4().hex[:10])
        now = time.monotonic()
        self._props = {k: v for k, v in self._props.items() if v["until"] > now}
        self._props[pid] = {"accept": accept, "decline": decline, "until": now + ttl_s, "armed": 0.0, "dl": decline_label,
                            "al": accept_label, "extra": extra, "el": extra_label if extra else ""}
        try:
            await self._api("sendMessage", chat_id=self.chat_id, text=text, disable_web_page_preview=True,
                            reply_markup=self._kb_of(pid, self._props[pid]))
        except Exception as e:  # noqa: BLE001
            log.warning("텔레그램 제안 보내기 실패 %r", e)
            self._props.pop(pid, None)
            return None
        return pid

    async def _answer(self, cq: dict, text: str) -> None:
        try:
            await self._api("answerCallbackQuery", callback_query_id=cq.get("id"), text=text[:180])
        except Exception:  # noqa: BLE001
            pass

    async def _set_kb(self, cq: dict, markup: dict | None) -> None:
        m = cq.get("message") or {}
        try:
            await self._api("editMessageReplyMarkup", chat_id=self.chat_id, message_id=m.get("message_id"),
                            reply_markup=markup or {"inline_keyboard": []})
        except Exception:  # noqa: BLE001
            pass

    async def handle_button(self, cq: dict) -> str | None:
        """버튼 누름: 등록된 대화방에서 온 것만. 수락은 '정말 수락'을 60초 안에 한 번 더 눌러야 실행."""
        chat = str(((cq.get("message") or {}).get("chat") or {}).get("id", ""))
        if chat != self.chat_id:
            return None
        kind, _, pid = str(cq.get("data") or "").partition(":")
        if kind == "menu":                               # /menu 버튼 (12-23)
            await self._answer(cq, "")
            if pid == "update":                          # 새 버전이면 '지금 업데이트' 버튼이 따로 온다
                out = await self._update_cmd()
                if out:
                    await self.reply(out, MENU_KB)
                return out or "(업데이트 안내)"
            out = await self.menu_text(pid)
            await self.reply(out, self.alerts_kb() if pid == "alerts" else MENU_KB)
            return out
        if kind == "tog":                                # 알림 설정 목록에서 한 줄 켜고 끄기
            from notify.mute import MUTABLE, muted, set_muted
            if pid not in MUTABLE:
                return None
            set_muted(pid, not muted(pid))
            await self._set_kb(cq, self.alerts_kb())
            st = "끔" if muted(pid) else "켬"
            await self._answer(cq, f"{MUTABLE[pid]}: {st}")
            return f"{pid} {st}"
        if kind in ("mute", "unmute"):                   # 알림 종류별 그만 받기·다시 받기 (notify/mute.py)
            from notify.mute import MUTABLE, keyboard, set_muted
            if not set_muted(pid, kind == "mute"):
                await self._answer(cq, "이 알림은 끌 수 없습니다")
                return None
            await self._set_kb(cq, keyboard(pid, kind == "mute"))
            lab = MUTABLE[pid]
            msg = (f"'{lab}' 알림을 받지 않습니다. 다시 받으려면 이 버튼이나 앱 설정 > 텔레그램 알림에서 켜세요"
                   if kind == "mute" else f"'{lab}' 알림을 다시 받습니다")
            await self._answer(cq, msg[:190])
            return msg
        p = self._props.get(pid)
        now = time.monotonic()
        if p is None and pid.startswith("k") and self.resolver is not None:
            got = self.resolver(pid[1:])                 # 다시 켠 뒤: 아직 남아 있는 제안이면 이어서
            if got:
                acc, dec, dl = got[:3]
                ex = got[4] if len(got) > 4 else None
                p = self._props[pid] = {"accept": acc, "decline": dec, "until": now + 86400, "armed": 0.0, "dl": dl,
                                        "al": got[3] if len(got) > 3 else "수락", "extra": ex,
                                        "el": (got[5] if len(got) > 5 else "") if ex else ""}
        if p is None or p["until"] < now:
            await self._answer(cq, "지난 제안입니다. 프로그램 대시보드에서 확인하세요")
            await self._set_kb(cq, None)
            return "만료"
        if kind in ("a", "x"):
            if kind == "x" and not p.get("extra"):
                return None
            p["armed"] = now + 60
            p["armk"] = "z" if kind == "x" else "y"
            await self._set_kb(cq, self._kb(pid, armed=True, accept_label=p.get("al", "수락"), extra_label=p.get("el", ""),
                                            armed_kind=p["armk"]))
            await self._answer(cq, "한 번 더 눌러야 적용됩니다 (60초)")
            return "확인 대기"
        if kind == "c":
            p["armed"] = 0.0
            await self._set_kb(cq, self._kb_of(pid, p))
            await self._answer(cq, "취소했습니다")
            return "취소"
        if kind in ("y", "z") and (p["armed"] < now or p.get("armk", "y") != kind):
            p["armed"] = 0.0
            await self._set_kb(cq, self._kb_of(pid, p))
            lab = p.get("el") if kind == "z" else p.get("al", "수락")
            await self._answer(cq, f"시간이 지났습니다. {lab}을 다시 눌러 주세요")
            return "확인 만료"
        fn = p["accept"] if kind == "y" else p.get("extra") if kind == "z" else p["decline"] if kind == "d" else None
        if fn is None:
            return None
        self._props.pop(pid, None)
        await self._set_kb(cq, None)
        try:
            out = await fn()
        except Exception as e:  # noqa: BLE001
            out = f"적용하지 못했습니다: {e!r}"[:200]
        await self._answer(cq, out)
        await self.reply(("✅ " if kind in ("y", "z") else "🙅 ") + out)
        return out

    # ------------------------------------------------------------------ 명령 처리
    async def handle(self, msg: dict) -> str | None:
        chat = str((msg.get("chat") or {}).get("id", ""))
        text = (msg.get("text") or "").strip()
        if chat != self.chat_id or not text:
            return None                                  # 등록 안 된 대화는 답도 하지 않음
        if msg.get("date", 0) < self._started - 5:
            return None
        cmd0 = text.split()[0].split("@")[0].lower() if text.startswith("/") else ""
        if cmd0 in ("/hide", "/unhide") and self.on_hide is not None:
            arg = text.split(None, 1)[1] if len(text.split(None, 1)) > 1 else ""
            out = await self.on_hide(arg, cmd0 == "/hide")
            await self.reply(out)
            return out
        if cmd0 in ("/save", "/모으기") and self.on_save is not None:
            arg = text.split(None, 1)[1] if len(text.split(None, 1)) > 1 else ""
            try:
                out = await self.on_save(arg)
            except Exception as e:  # noqa: BLE001
                log.warning("텔레그램 모으기 금액 요청 실패 %r", e)
                out = f"요청을 처리하지 못했습니다: {e!r}"[:200]
            if out:
                await self.reply(out)
            return out or "(모으기 금액 제안)"
        if self.on_sell is not None and (cmd0 in ("/sell", "/매도") or (not cmd0 and is_sell_text(text))):
            try:
                out = await self.on_sell(text.split(None, 1)[1] if cmd0 and len(text.split(None, 1)) > 1 else
                                         ("" if cmd0 else text))
            except Exception as e:  # noqa: BLE001
                log.warning("텔레그램 매도 요청 실패 %r", e)
                out = f"매도 요청을 처리하지 못했습니다: {e!r}"[:200]
            if out is not None:                          # None: 보유 종목과 안 맞는 말 → 묻기로
                if out:
                    await self.reply(out)
                return out or "(매도 제안)"
        if not text.startswith("/") or text.split()[0].split("@")[0].lower() in ("/ask", "/q", "/new"):
            if self.on_ask is None:
                return None
            cmd0 = text.split()[0].split("@")[0].lower() if text.startswith("/") else ""
            q = text.split(None, 1)[1] if cmd0 in ("/ask", "/q") and len(text.split(None, 1)) > 1 else ("" if cmd0 else text)
            # 답이 오래 걸릴 수 있어 따로 돌린다 (그동안 /stop 같은 명령도 받게)
            spawn(self._ask(q, cmd0 == "/new"))
            return "(묻기)"
        cmd = text.split()[0].split("@")[0].lower()
        out = await self._dispatch(cmd)
        if out:
            await self.reply(out)
        return out

    async def _ask(self, q: str, clear: bool) -> None:
        try:
            if clear:
                await self.on_ask("", True)
                await self.reply("대화를 새로 시작합니다. 궁금한 걸 그냥 보내세요.")
                return
            if not q.strip():
                await self.reply("물어볼 내용을 함께 보내세요. 예: 지금 왜 안 사?")
                return
            r = await self.on_ask(q, False)
            await self.reply(r.get("answer") if r.get("ok") else f"답을 받지 못했습니다: {r.get('msg')}")
        except Exception as e:  # noqa: BLE001
            log.warning("텔레그램 묻기 실패 %r", e)

    async def _update_cmd(self) -> str:
        if self.on_update is None:
            return "이 실행에서는 업데이트를 확인할 수 없습니다."
        try:
            return await self.on_update() or ""
        except Exception as e:  # noqa: BLE001
            log.warning("텔레그램 업데이트 확인 실패 %r", e)
            return f"업데이트를 확인하지 못했습니다: {e!r}"[:200]

    async def _all(self, cmd: str) -> list:
        return [await e.command(cmd) for e in self.engines.values()]

    @staticmethod
    def alerts_kb() -> dict:
        from notify.mute import MUTABLE, muted
        rows = [[{"text": ("🔕 " if muted(k) else "🔔 ") + v, "callback_data": f"tog:{k}"}] for k, v in MUTABLE.items()]
        return {"inline_keyboard": rows + [[{"text": "← 메뉴", "callback_data": "menu:home"}]]}

    async def menu_text(self, what: str) -> str:
        if what == "status":
            return self.status_text()
        if what == "my":
            out = [e.my.text() for e in self.engines.values() if getattr(e, "my", None) is not None]
            return "\n\n".join(out) or "실거래 모드에서만 볼 수 있습니다."
        if what == "save":
            return self.saver_text()
        if what == "paper":
            return self.on_paper() if self.on_paper is not None else "가상매매 성적을 아직 계산하지 않았습니다."
        if what == "alerts":
            return "받을 알림 (누르면 켜고 끕니다. 장애·안전 경고는 항상 옵니다)"
        return "무엇을 볼까요?"

    def saver_text(self) -> str:
        from core.market import fmt_money
        for m, e in self.engines.items():
            sv = getattr(e, "saver", None)
            if sv is None:
                continue
            v = sv.view()
            if not v.get("on"):
                return "장기 모으기는 꺼져 있습니다."
            lines = [f"장기 모으기 · 매 거래일 {fmt_money(m, v['amount'])}"
                     + (" (직접 정함)" if v.get("manual") else " (자동)" if v.get("auto") else ""),
                     f"모은 자산 {v['shares']}주 · 평가 {fmt_money(m, v['value'])} · 넣은 돈 {fmt_money(m, v['invested'])}"
                     + (f" ({fmt_money(m, v['gain'], signed=True)})" if v["shares"] else ""),
                     f"아직 안 쓴 돈 {fmt_money(m, v['carry'])}"]
            if v.get("note"):
                lines.append(f"최근: {v['note']}")
            if v.get("cash"):
                lines.append(f"💳 {v['cash']['msg']}")
            mp = v.get("month")
            if mp and mp.get("text"):
                lines.append(mp["text"])
            if self.on_save is not None:
                lines.append("하루 금액 바꾸기: /save 5000 (자동으로: /save auto)")
            return "\n".join(lines)
        return "장기 모으기를 쓸 수 없는 실행입니다."

    async def _dispatch(self, cmd: str) -> str:
        if cmd in ("/start", "/menu", "/메뉴"):
            await self.reply("무엇을 볼까요? (명령어 목록: /help)", MENU_KB)
            return ""
        if cmd == "/help":
            return HELP
        if cmd in ("/update", "/업데이트"):
            return await self._update_cmd()
        if cmd == "/status":
            return self.status_text()
        if cmd in ("/my", "/mine", "/내주식"):
            out = [e.my.text() for e in self.engines.values() if getattr(e, "my", None) is not None]
            return "\n\n".join(out) or "실거래 모드에서만 볼 수 있습니다."
        if cmd in ("/kill", "/stop"):
            await self._all("halt")
            return "자동 매매를 정지했습니다. 국내·미국 신규 매수를 멈추고 미체결 매수를 취소했습니다. 다시 시작: /go"
        if cmd in ("/unkill", "/start_trading", "/go"):
            rs = await self._all("unhalt")
            if any((r or {}).get("locked") for r in rs):
                return ("자동 매매를 켰지만 실거래 잠금 중이라 실제로는 사지 않습니다. 가상 매매는 계속 돌고 있습니다. "
                        "잠금은 PC 앱 설정에서만 풀 수 있습니다.")
            return "자동 매매를 다시 시작합니다."
        if cmd == "/close":
            n = sum(len(e.pf.positions) for e in self.engines.values())
            if n == 0:
                return "보유 포지션이 없습니다."
            self._close_until = time.monotonic() + 60
            return f"보유 {n}종목을 시장가로 모두 종료합니다. 60초 안에 /confirm 을 보내면 실행합니다."
        if cmd == "/confirm":
            if time.monotonic() > self._close_until:
                return "확인할 종료 요청이 없습니다. 먼저 /close 를 보내세요."
            self._close_until = 0.0
            await self._all("close_all")
            return "포지션 종료 주문을 냈습니다. 자동 매매는 계속 돌아갑니다 (멈추려면 /stop)."
        return "모르는 명령입니다.\n\n" + HELP

    def status_text(self) -> str:
        from core.market import fmt_money
        lines = []
        for m, e in self.engines.items():
            r = e.risk
            state = ("실거래 잠금" if getattr(e, "live_locked", bool)() else "정지됨" if r.manual_pause else r.auto_hold or
                     ("일일 손실 한도 도달" if r.kill.active else "자동 매매 중"))
            lines.append(f"[{e.prof.label}] {e.phase.label} · {state}")
            lines.append(f"  오늘 손익 {fmt_money(m, e.pf.daily_pnl(), signed=True)} · 전략 {e.auto_label()}")
            for sym, p in e.pf.positions.items():
                lines.append(f"  {p.name or sym} {p.qty}주 평가 {fmt_money(m, p.unrealized(), signed=True)}")
            my = getattr(e, "my", None)
            if my is not None and my.rows:
                v = my.view()
                low = sum(1 for r in my.rows if r["below"])
                lines.append(f"  내 주식 {len(my.rows)}종목 {fmt_money(m, v['pnl'], signed=True)} ({v['pct'] * 100:+.1f}%)"
                             + (f" · 손절선 아래 {low}" if low else "") + " · 자세히 /my")
        return "\n".join(lines) or "실행 중인 엔진이 없습니다."
