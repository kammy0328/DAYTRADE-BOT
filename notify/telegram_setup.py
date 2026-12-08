"""설정 화면에서 텔레그램 연결: chat id 찾기, 금고에 암호화 저장, 시험 발송.

토큰은 화면에서 사용자가 직접 넣고, 시작 암호로 잠긴 금고(vault.bin)에만 저장한다. 로그·화면에 다시 보이지 않는다.
"""
from __future__ import annotations

import asyncio
import re

import aiohttp

API = "https://api.telegram.org/bot{token}/{method}"
TOKEN_RE = re.compile(r"^\d{5,12}:[A-Za-z0-9_-]{30,}$")


def valid_token(token: str) -> bool:
    return bool(TOKEN_RE.match(token or ""))


def mask(v: str) -> str:
    v = str(v or "")
    return ("…" + v[-4:]) if len(v) > 4 else ("설정됨" if v else "")


async def _call(token: str, method: str, payload: dict | None = None, session=None) -> dict:
    own = session is None
    s = session or aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10))
    try:
        async with s.post(API.format(token=token, method=method), json=payload or {}) as r:
            try:
                return await r.json(content_type=None)
            except ValueError:
                return {"ok": False, "description": f"HTTP {r.status}"}
    except (aiohttp.ClientError, asyncio.TimeoutError) as e:
        return {"ok": False, "description": f"연결 실패 ({type(e).__name__})"}
    finally:
        if own:
            await s.close()


async def find_chats(token: str, session=None) -> dict:
    """봇에게 최근 메시지를 보낸 대화방 목록. 사용자가 봇에게 아무 말이나 먼저 보내야 보인다."""
    if not valid_token(token):
        return {"ok": False, "msg": "봇 토큰 형식이 아닙니다 (예: 123456789:ABC...). BotFather 가 준 값을 그대로 붙여 넣으세요"}
    me = await _call(token, "getMe", session=session)
    if not me.get("ok"):
        return {"ok": False, "msg": "토큰이 맞지 않습니다: " + str(me.get("description") or "확인 실패")}
    up = await _call(token, "getUpdates", {"limit": 50, "timeout": 0}, session=session)
    chats = {}
    for u in up.get("result") or []:
        m = u.get("message") or u.get("edited_message") or u.get("channel_post") or {}
        c = m.get("chat") or {}
        if "id" in c:
            name = c.get("title") or " ".join(x for x in (c.get("first_name"), c.get("last_name")) if x) or c.get("username") or ""
            chats[str(c["id"])] = name
    bot = (me.get("result") or {}).get("username", "")
    if not chats:
        return {"ok": False, "bot": bot, "msg": f"아직 받은 메시지가 없습니다. 텔레그램에서 @{bot} 에게 아무 말이나 보낸 뒤 다시 누르세요"}
    return {"ok": True, "bot": bot, "chats": [{"id": k, "name": v} for k, v in chats.items()]}


async def send_test(token: str, chat_id: str, text: str, session=None) -> dict:
    r = await _call(token, "sendMessage", {"chat_id": chat_id, "text": text, "disable_web_page_preview": True}, session=session)
    if r.get("ok"):
        return {"ok": True}
    return {"ok": False, "msg": "보내지 못했습니다: " + str(r.get("description") or "알 수 없는 오류")}
