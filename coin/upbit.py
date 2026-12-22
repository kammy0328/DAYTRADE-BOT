"""업비트 Open API (코인 현물 실거래). 키는 data/keys.bin (Windows 암호화)에만 둔다.

- 인증: JWT(HS256) — access_key, nonce, 쿼리가 있으면 query_hash(SHA512)
- 시장가 매수는 원화 금액(ord_type=price), 시장가 매도는 수량(ord_type=market)
- 최소 주문 5,000원. 업비트 API 는 등록한 IP 에서만 주문이 된다 (업비트 사이트에서 키 만들 때 PC 공인 IP 등록)
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import logging
import ssl
import uuid
from urllib.parse import unquote, urlencode

import aiohttp

from core.live_lock import MSG as LOCK_MSG, live_lock

log = logging.getLogger("coin")
BASE = "https://api.upbit.com/v1"
MIN_KRW = 5000


class UpbitError(Exception):
    pass


def _b64(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def make_jwt(access: str, secret: str, query: dict | None = None, nonce: str | None = None) -> str:
    payload = {"access_key": access, "nonce": nonce or str(uuid.uuid4())}
    if query:
        qs = unquote(urlencode(query, doseq=True))
        payload["query_hash"] = hashlib.sha512(qs.encode()).hexdigest()
        payload["query_hash_alg"] = "SHA512"
    head = _b64(json.dumps({"alg": "HS256", "typ": "JWT"}, separators=(",", ":")).encode())
    body = _b64(json.dumps(payload, separators=(",", ":")).encode())
    sig = hmac.new(secret.encode(), f"{head}.{body}".encode(), hashlib.sha256).digest()
    return f"{head}.{body}.{_b64(sig)}"


class Upbit:
    def __init__(self, access: str = "", secret: str = ""):
        self.access, self.secret = access, secret
        self._s: aiohttp.ClientSession | None = None

    @property
    def ready(self) -> bool:
        return bool(self.access and self.secret)

    async def _sess(self) -> aiohttp.ClientSession:
        if self._s is None or self._s.closed:
            self._s = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15), trust_env=True,
                                            connector=aiohttp.TCPConnector(ssl=ssl.create_default_context()))
        return self._s

    async def close(self) -> None:
        if self._s is not None and not self._s.closed:
            await self._s.close()

    async def _req(self, method: str, path: str, params: dict | None = None, private: bool = False):
        s = await self._sess()
        headers = {"Accept": "application/json"}
        if private:
            if not self.ready:
                raise UpbitError("업비트 키가 없습니다")
            headers["Authorization"] = "Bearer " + make_jwt(self.access, self.secret, params)
        url = BASE + path
        for i in range(3):
            if method != "GET" and str((params or {}).get("side") or "").lower() == "bid" and live_lock().on:
                raise UpbitError(LOCK_MSG)               # 실거래 잠금: 매수만 막는다 (매도·조회는 그대로)
            try:
                if method == "GET":
                    async with s.get(url, params=params, headers=headers) as r:
                        body = await r.json(content_type=None)
                        st = r.status
                else:
                    async with s.request(method, url, json=params, headers=headers) as r:
                        body = await r.json(content_type=None)
                        st = r.status
            except (aiohttp.ClientError, asyncio.TimeoutError) as e:
                if i == 2:
                    raise UpbitError(f"업비트 연결 실패 ({type(e).__name__})") from None
                await asyncio.sleep(1 + i)
                continue
            if st == 429 and i < 2:
                await asyncio.sleep(1 + i)
                continue
            if st >= 400:
                err = (body or {}).get("error", {}) if isinstance(body, dict) else {}
                raise UpbitError(f"업비트 {st}: {err.get('name', '')} {err.get('message', '')}".strip())
            return body
        raise UpbitError("업비트 응답 없음")

    # ------------------------------------------------------------------ 공개
    async def tickers(self, markets: list[str]) -> dict[str, dict]:
        rows = await self._req("GET", "/ticker", {"markets": ",".join(markets)})
        return {r["market"]: r for r in rows or []}

    async def days(self, market: str, count: int = 30) -> list[tuple]:
        """일봉 (오래된 것부터): (날 시작 UTC 초, 시가, 고가, 저가, 종가). 업비트 일봉은 한국 09:00(UTC 00:00) 기준."""
        from datetime import datetime, timezone
        rows = await self._req("GET", "/candles/days", {"market": market, "count": count})
        out = []
        for r in reversed(rows or []):
            t = int(datetime.fromisoformat(r["candle_date_time_utc"]).replace(tzinfo=timezone.utc).timestamp())
            out.append((t, float(r["opening_price"]), float(r["high_price"]), float(r["low_price"]), float(r["trade_price"])))
        return out

    # ------------------------------------------------------------------ 계좌·주문
    async def accounts(self) -> dict[str, dict]:
        rows = await self._req("GET", "/accounts", private=True)
        return {r["currency"]: {"balance": float(r["balance"]), "locked": float(r["locked"]),
                                "avg": float(r.get("avg_buy_price") or 0)} for r in rows or []}

    async def buy_krw(self, market: str, krw: float) -> dict:
        krw = int(krw)
        if krw < MIN_KRW:
            raise UpbitError(f"최소 주문 {MIN_KRW:,}원 미만")
        return await self._req("POST", "/orders", {"market": market, "side": "bid", "price": str(krw), "ord_type": "price"}, True)

    async def sell_volume(self, market: str, volume: float) -> dict:
        v = f"{volume:.8f}".rstrip("0").rstrip(".")
        return await self._req("POST", "/orders", {"market": market, "side": "ask", "volume": v, "ord_type": "market"}, True)

    async def order(self, uid: str) -> dict:
        return await self._req("GET", "/order", {"uuid": uid}, True)

    async def wait_done(self, uid: str, timeout: float = 20.0) -> dict:
        """주문이 끝날 때까지(체결 완료·취소). 체결 수량·평균가·수수료를 돌려준다."""
        loop = asyncio.get_running_loop()
        end = loop.time() + timeout
        o = {}
        while loop.time() < end:
            o = await self.order(uid)
            if o.get("state") in ("done", "cancel"):
                break
            await asyncio.sleep(0.7)
        vol = sum(float(t["volume"]) for t in o.get("trades", []) or [])
        funds = sum(float(t["funds"]) for t in o.get("trades", []) or [])
        return {"state": o.get("state"), "volume": vol, "avg": funds / vol if vol else 0.0, "funds": funds,
                "fee": float(o.get("paid_fee") or 0)}
