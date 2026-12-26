"""Claude API (Messages) 최소 클라이언트: JSON 으로 답을 받고, 하루 사용 금액을 기록·제한한다.

모델·가격·버전 (platform.claude.com/docs, 2026-12 확인)
- claude-haiku-5-5: 입력 $0.10 · 출력 $0.50 / 100만 토큰부터 → 재료 판단 (자주, 짧게)
- claude-sonnet-5-5: 입력 $2 · 출력 $10 / 100만 토큰 → 전략 후보 제안 (하루 한 번)
- anthropic-version: 2026-10-21 (temperature 같은 샘플링 인자는 보내지 않는다)
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from datetime import date
from pathlib import Path

import aiohttp

log = logging.getLogger("claude")

API_URL = "https://api.anthropic.com/v1/messages"
API_VERSION = "2026-10-21"
MODEL_FAST = "claude-haiku-5-5"
MODEL_SMART = "claude-sonnet-5-5"
PRICES = {MODEL_FAST: (0.10, 0.50), MODEL_SMART: (2.0, 10.0)}   # 달러 / 100만 토큰 (입력, 출력)
WEB_SEARCH_TOOL = "web_search_20250305"     # 서버 웹 검색 도구 (모든 모델 지원, 검색 1회 $0.01)


def parse_json(text: str):
    """답에서 JSON 하나를 꺼낸다 (```json 블록이나 앞뒤 설명이 붙어 와도)."""
    text = (text or "").strip()
    m = re.search(r"```(?:json)?\s*(.+?)```", text, re.S)
    if m:
        text = m.group(1).strip()
    for opener, closer in (("{", "}"), ("[", "]")):
        i, j = text.find(opener), text.rfind(closer)
        if 0 <= i < j:
            chunk = text[i:j + 1]
            for cand in (chunk, re.sub(r",\s*([}\]])", r"\1", chunk)):     # 끝 쉼표가 붙어 와도
                try:
                    return json.loads(cand)
                except ValueError:
                    continue
    return None


class Claude:
    def __init__(self, api_key: str, usage_path: Path, daily_usd: float = 1.0):
        self.key = api_key or ""
        self.usage_path = usage_path
        self.daily_usd = daily_usd
        self._session: aiohttp.ClientSession | None = None
        self.last_error = ""

    @property
    def ready(self) -> bool:
        return bool(self.key)

    # ------------------------------------------------------------------ 사용량 (하루 단위, 파일에 남겨 재시작해도 이어감)
    def usage(self) -> dict:
        try:
            u = json.loads(self.usage_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            u = {}
        if u.get("day") != date.today().isoformat():
            u = {"day": date.today().isoformat(), "calls": 0, "usd": 0.0, "by": {}}
        return u

    def _add_usage(self, model: str, tin: int, tout: int, purpose: str, extra_usd: float = 0.0) -> None:
        u = self.usage()
        pin, pout = PRICES.get(model, (2.0, 10.0))
        cost = tin / 1e6 * pin + tout / 1e6 * pout + extra_usd
        u["calls"] += 1
        u["usd"] = round(u["usd"] + cost, 6)
        b = u["by"].setdefault(purpose, {"calls": 0, "usd": 0.0})
        b["calls"] += 1
        b["usd"] = round(b["usd"] + cost, 6)
        try:
            self.usage_path.parent.mkdir(parents=True, exist_ok=True)
            self.usage_path.write_text(json.dumps(u), encoding="utf-8")
        except OSError:
            pass

    SAFETY_USD = 20.0

    def _cap(self) -> float:
        return self.daily_usd if self.daily_usd and self.daily_usd > 0 else self.SAFETY_USD
      # 한도를 '제한 없음'으로 둬도 하루 이만큼은 넘지 않는다 (오류로 같은 질문을 계속 보내는 경우 막기)

    def over_budget(self) -> bool:
        used = self.usage()["usd"]
        cap = self.daily_usd if self.daily_usd and self.daily_usd > 0 else self.SAFETY_USD
        return used >= cap

    # ------------------------------------------------------------------ 호출
    async def ask_json(self, system: str, user: str, model: str = MODEL_FAST, max_tokens: int = 600,
                       purpose: str = "", schema: dict | None = None) -> object | None:
        """JSON 답을 기대하는 질문. 키 없음·예산 초과·오류면 None (매매는 영향 없음).
        schema 를 주면 도구 호출 형식으로 받아 API 가 JSON 모양을 보장한다 (12-09: 자산 배분 답을 JSON 으로 못 읽던 문제)."""
        if not self.ready:
            self.last_error = "Claude API 키 없음"
            return None
        if self.over_budget():
            self.last_error = f"오늘 사용 한도 ${self._cap():.2f} 도달"
            return None
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=60))
        body = {"model": model, "max_tokens": max_tokens, "system": system,
                "messages": [{"role": "user", "content": user}]}
        if schema is not None:
            body["tools"] = [{"name": "answer", "description": "판단 결과를 이 형식으로 낸다 (반드시 이 도구로 답한다)",
                              "input_schema": schema}]
            body["system"] = system + "\n\n답은 반드시 answer 도구를 한 번 호출해서 낸다."
            # 12-09: 이 모델은 tool_choice 'tool'(강제)을 받지 않아 HTTP 400 → 'auto' 로 (도구를 쓰라고 지시하고, 글로 와도 읽는다)
            if not getattr(self, "_no_forced_tool", False):
                body["tool_choice"] = {"type": "tool", "name": "answer"}
        headers = {"x-api-key": self.key, "anthropic-version": API_VERSION, "content-type": "application/json"}
        for attempt in range(3):
            try:
                async with self._session.post(API_URL, json=body, headers=headers) as r:
                    data = await r.json(content_type=None)
                    if r.status == 200:
                        usage = data.get("usage") or {}
                        self._add_usage(model, int(usage.get("input_tokens") or 0), int(usage.get("output_tokens") or 0), purpose)
                        blocks = data.get("content") or []
                        tool = next((c.get("input") for c in blocks if c.get("type") == "tool_use"), None)
                        text = "".join(c.get("text", "") for c in blocks if c.get("type") == "text")
                        self.last_error = ""
                        out = tool if isinstance(tool, (dict, list)) else parse_json(text)
                        if out is None:
                            cut = data.get("stop_reason") == "max_tokens"
                            self.last_error = "답이 길어 중간에 잘림" if cut else "답을 JSON 으로 읽지 못함"
                            # 12-27: 글이 한 글자도 없이 잘린 적이 있다 (12-26 review · 12-27 candidates) → 토큰이 어느 블록에
                            # 쓰였는지 알 수 있게 블록 종류와 출력 토큰 수를 함께 남긴다 (동작은 그대로)
                            kinds = ",".join(str(c.get("type")) for c in blocks) or "없음"
                            log.warning("Claude %s: %s · 답 앞부분 %r · 블록 %s · 출력 %s/%s 토큰", purpose or "ask_json",
                                        self.last_error, text[:200], kinds, usage.get("output_tokens"), body["max_tokens"])
                            if cut and attempt < 2:
                                body["max_tokens"] = int(body["max_tokens"] * 2)
                                continue
                        return out
                    err = (data.get("error") or {}).get("message") if isinstance(data, dict) else ""
                    self.last_error = f"HTTP {r.status}: {err or ''}"[:160]
                    if r.status == 400 and "tool_choice" in str(err) and "tool_choice" in body and attempt < 2:
                        self._no_forced_tool = True           # 강제 도구 호출을 못 쓰는 모델: 빼고 바로 다시
                        body.pop("tool_choice", None)
                        continue
                    if r.status in (429, 500, 502, 503, 529) and attempt < 2:
                        await asyncio.sleep(2 * (attempt + 1))
                        continue
                    return None
            except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as e:
                self.last_error = f"연결 실패 ({type(e).__name__})"
                if attempt < 2:
                    await asyncio.sleep(2)
                    continue
                return None
        return None

    async def ask_web_json(self, system: str, user: str, schema: dict, model: str = MODEL_FAST, max_tokens: int = 1500,
                           max_uses: int = 4, purpose: str = "web") -> tuple[dict | None, list[dict]]:
        """웹 검색(서버 도구)으로 찾아 본 뒤 answer 도구로 JSON 을 낸다. (답, 인용된 출처 [{title, url}]).
        검색은 1회 $0.01 (platform.claude.com 웹 검색 도구, 2026-12 확인). 키 없음·한도·오류면 (None, [])."""
        if not self.ready:
            self.last_error = "Claude API 키가 없습니다 (설정 > AI·재료)"
            return None, []
        if self.over_budget():
            self.last_error = f"오늘 Claude 사용 한도 ${self._cap():.2f}에 닿았습니다"
            return None, []
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=120))
        msgs: list[dict] = [{"role": "user", "content": user}]
        body = {"model": model, "max_tokens": max_tokens,
                "system": system + "\n\n먼저 web_search 로 찾아 본 뒤, 답은 반드시 answer 도구를 한 번 호출해서 낸다.",
                "messages": msgs,
                "tools": [{"type": WEB_SEARCH_TOOL, "name": "web_search", "max_uses": max_uses},
                          {"name": "answer", "description": "찾은 내용을 이 형식으로 낸다", "input_schema": schema}]}
        headers = {"x-api-key": self.key, "anthropic-version": API_VERSION, "content-type": "application/json"}
        sources: dict[str, str] = {}
        for _turn in range(4):                   # pause_turn(긴 검색)이면 이어서
            data = None
            for attempt in range(3):
                try:
                    async with self._session.post(API_URL, json=body, headers=headers) as r:
                        data = await r.json(content_type=None)
                        if r.status == 200:
                            break
                        err = (data.get("error") or {}).get("message") if isinstance(data, dict) else ""
                        self.last_error = f"HTTP {r.status}: {err or ''}"[:160]
                        data = None
                        if r.status in (429, 500, 502, 503, 529) and attempt < 2:
                            await asyncio.sleep(2 * (attempt + 1))
                            continue
                        return None, []
                except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as e:
                    self.last_error = f"연결 실패 ({type(e).__name__})"
                    if attempt < 2:
                        await asyncio.sleep(2)
                        continue
                    return None, []
            if data is None:
                return None, []
            usage = data.get("usage") or {}
            searches = int(((usage.get("server_tool_use") or {}).get("web_search_requests")) or 0)
            self._add_usage(model, int(usage.get("input_tokens") or 0), int(usage.get("output_tokens") or 0), purpose,
                            extra_usd=searches * 0.01)
            blocks = data.get("content") or []
            for b in blocks:
                for c in b.get("citations") or []:
                    if c.get("url"):
                        sources.setdefault(c["url"], c.get("title") or c["url"])
            tool = next((c.get("input") for c in blocks if c.get("type") == "tool_use" and c.get("name") == "answer"), None)
            if isinstance(tool, dict):
                self.last_error = ""
                return tool, [{"title": t, "url": u} for u, t in sources.items()]
            if data.get("stop_reason") == "pause_turn":
                msgs.append({"role": "assistant", "content": blocks})
                continue
            text = "".join(c.get("text", "") for c in blocks if c.get("type") == "text")
            out = parse_json(text)
            if isinstance(out, dict):
                self.last_error = ""
                return out, [{"title": t, "url": u} for u, t in sources.items()]
            self.last_error = "검색 결과를 정리하지 못했습니다"
            return None, [{"title": t, "url": u} for u, t in sources.items()]
        self.last_error = "검색이 너무 길어졌습니다"
        return None, []

    async def ask_text(self, system: str, messages: list[dict], model: str = MODEL_SMART, max_tokens: int = 900,
                       purpose: str = "") -> str | None:
        """여러 번 주고받는 대화형 질문 (화면 '봇에게 묻기'). 키 없음·예산 초과·오류면 None, 이유는 last_error."""
        if not self.ready:
            self.last_error = "Claude API 키가 없습니다 (설정 > AI·재료)"
            return None
        if self.over_budget():
            self.last_error = (f"오늘 Claude 사용 한도 ${self._cap():.2f}에 닿았습니다 (설정 > AI·재료에서 바꿀 수 있음)" if self.daily_usd > 0
                               else f"오늘 Claude 사용이 안전 한도 ${self._cap():.0f}에 닿았습니다 (오류로 같은 요청이 반복된 것일 수 있음)")
            return None
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=60))
        body = {"model": model, "max_tokens": max_tokens, "system": system, "messages": messages}
        headers = {"x-api-key": self.key, "anthropic-version": API_VERSION, "content-type": "application/json"}
        for attempt in range(3):
            try:
                async with self._session.post(API_URL, json=body, headers=headers) as r:
                    data = await r.json(content_type=None)
                    if r.status == 200:
                        usage = data.get("usage") or {}
                        self._add_usage(model, int(usage.get("input_tokens") or 0), int(usage.get("output_tokens") or 0), purpose)
                        self.last_error = ""
                        self.last_stop = data.get("stop_reason") or ""          # "max_tokens" 면 답이 잘림
                        # 끝 공백만 뗀다 (이어 받은 답의 앞 공백은 문장을 잇는 데 필요)
                        return "".join(c.get("text", "") for c in data.get("content") or [] if c.get("type") == "text").rstrip()
                    err = (data.get("error") or {}).get("message") if isinstance(data, dict) else ""
                    self.last_error = f"HTTP {r.status}: {err or ''}"[:160]
                    if r.status in (429, 500, 502, 503, 529) and attempt < 2:
                        await asyncio.sleep(2 * (attempt + 1))
                        continue
                    return None
            except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as e:
                self.last_error = f"연결 실패 ({type(e).__name__})"
                if attempt < 2:
                    await asyncio.sleep(2)
                    continue
                return None
        return None

    async def test(self) -> dict:
        t0 = time.monotonic()
        out = await self.ask_json("JSON 으로만 답한다.", '{"ok": true} 를 그대로 돌려줘.', MODEL_FAST, 20, "test")
        if isinstance(out, dict) and out.get("ok"):
            return {"ok": True, "msg": f"연결됨 ({(time.monotonic() - t0):.1f}초)"}
        return {"ok": False, "msg": self.last_error or "응답 확인 실패"}

    async def close(self) -> None:
        if self._session is not None and not self._session.closed:
            await self._session.close()
