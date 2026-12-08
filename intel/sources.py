"""재료 자료원: 국내 공시(DART), 국내 뉴스(네이버 검색), 미국 공시(SEC EDGAR).

- DART list.json: 오늘 공시를 최신순으로 받아 종목코드(stock_code)별로 모은다. 2분마다, 이미 본 접수번호가 나오면 멈춤.
  하루 2만 회 한도 안에서 쓴다 (보통 한 번에 1~2쪽).
- 네이버 뉴스: 종목 이름으로 최신순 검색 (하루 2만5천 회 한도). 개발자센터(openapi.naver.com) 키와
  NAVER API HUB(ncloud) 키 둘 다 받는다: 앞쪽이 안 되면 뒤쪽 주소로 한 번 더 시도하고, 된 쪽을 기억한다.
- SEC EDGAR: 키 없이 되지만 연락처(이메일)가 들어간 User-Agent 를 요구한다. 설정에 이메일이 있을 때만 쓴다.
"""
from __future__ import annotations

import asyncio
import html
import json
import logging
import re
import time
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path

import aiohttp

log = logging.getLogger("intel")

DART_LIST = "https://opendart.fss.or.kr/api/list.json"
NAVER_DEV = "https://openapi.naver.com/v1/search/news.json"
NAVER_HUB = "https://naverapihub.apigw.ntruss.com/search/v1/news"
SEC_TICKERS = "https://www.sec.gov/files/company_tickers.json"
SEC_SUBMIT = "https://data.sec.gov/submissions/CIK{cik:010d}.json"
SEC_FORMS = {"8-K", "6-K", "S-1", "S-3", "424B4", "424B5", "SC 13D", "SC 13G", "10-Q", "10-K", "DEF 14A"}

_TAG = re.compile(r"<[^>]+>")


def clean(s: str) -> str:
    return html.unescape(_TAG.sub("", s or "")).strip()


async def _get_json(session: aiohttp.ClientSession, url: str, params=None, headers=None) -> tuple[int, object]:
    try:
        async with session.get(url, params=params, headers=headers) as r:
            try:
                return r.status, await r.json(content_type=None)
            except ValueError:
                return r.status, None
    except (aiohttp.ClientError, asyncio.TimeoutError) as e:
        return 0, {"error": type(e).__name__}


class Dart:
    def __init__(self, key: str):
        self.key = key or ""
        self.seen: set[str] = set()
        self.by_code: dict[str, list[dict]] = {}
        self.day = ""
        self.error = ""
        self.at = 0.0

    @property
    def ready(self) -> bool:
        return bool(self.key)

    async def poll(self, session: aiohttp.ClientSession, now: datetime) -> int:
        """오늘 새 공시를 받아 종목별로 모은다. 새로 본 건수를 돌려준다."""
        if not self.ready:
            return 0
        today = now.strftime("%Y%m%d")
        if today != self.day:
            self.day, self.seen, self.by_code = today, set(), {}
        new = 0
        for page in range(1, 6 if not self.seen else 3):
            st, js = await _get_json(session, DART_LIST, {"crtfc_key": self.key, "bgn_de": today, "end_de": today,
                                                           "page_no": page, "page_count": 100})
            if not isinstance(js, dict):
                self.error = f"DART 응답 없음 ({st})"
                break
            code = js.get("status")
            if code == "013":                # 오늘 공시 없음
                self.error = ""
                break
            if code != "000":
                self.error = f"DART {code}: {js.get('message', '')}"[:120]
                break
            self.error = ""
            stop = False
            for it in js.get("list") or []:
                rno = it.get("rcept_no")
                if not rno or rno in self.seen:
                    stop = True
                    continue
                self.seen.add(rno)
                sc = (it.get("stock_code") or "").strip()
                if not sc:
                    continue
                new += 1
                self.by_code.setdefault(sc, []).append({
                    "src": "공시", "id": f"dart:{rno}", "title": clean(it.get("report_nm")), "who": it.get("flr_nm", ""),
                    "t": now.isoformat(timespec="minutes"),           # 접수 시각은 안 주므로 처음 본 시각
                    "link": f"https://dart.fss.or.kr/dsaf001/main.do?rcpNo={rno}"})
            if stop or int(js.get("total_page") or 1) <= page:
                break
        self.at = time.time()
        return new

    def for_stock(self, code: str) -> list[dict]:
        return list(self.by_code.get(code, []))


class NaverNews:
    def __init__(self, cid: str, secret: str):
        self.cid, self.secret = cid or "", secret or ""
        self.mode = ""          # "dev" | "hub" (처음 성공한 쪽)
        self.error = ""

    @property
    def ready(self) -> bool:
        return bool(self.cid and self.secret)

    async def search(self, session: aiohttp.ClientSession, query: str, n: int = 8) -> list[dict]:
        if not self.ready:
            return []
        params = {"query": query, "display": n, "sort": "date"}
        tries = [self.mode] if self.mode else ["dev", "hub"]
        for m in tries:
            url, hd = ((NAVER_DEV, {"X-Naver-Client-Id": self.cid, "X-Naver-Client-Secret": self.secret}) if m == "dev"
                       else (NAVER_HUB, {"X-NCP-APIGW-API-KEY-ID": self.cid, "X-NCP-APIGW-API-KEY": self.secret}))
            st, js = await _get_json(session, url, {**params, **({"format": "json"} if m == "hub" else {})}, hd)
            if st == 200 and isinstance(js, dict) and "items" in js:
                self.mode, self.error = m, ""
                out = []
                for it in js["items"]:
                    try:
                        t = parsedate_to_datetime(it.get("pubDate", "")).isoformat(timespec="minutes")
                    except (TypeError, ValueError):
                        t = ""
                    link = it.get("originallink") or it.get("link") or ""
                    out.append({"src": "뉴스", "id": f"news:{link}", "title": clean(it.get("title")),
                                "desc": clean(it.get("description"))[:160], "t": t, "link": link})
                return out
            self.error = f"네이버 뉴스 {st}: {(js or {}).get('errorMessage', '') if isinstance(js, dict) else ''}"[:120]
        return []


class Edgar:
    """미국 공시. 연락처 이메일이 있어야 SEC 가 받아 준다."""

    def __init__(self, email: str, cache_dir: Path):
        self.email = (email or "").strip()
        self.cache = cache_dir / "sec_tickers.json"
        self.ciks: dict[str, int] = {}
        self.error = ""

    @property
    def ready(self) -> bool:
        return "@" in self.email

    def _ua(self) -> dict:
        return {"User-Agent": f"DaytradeBot personal research {self.email}", "Accept-Encoding": "gzip, deflate"}

    async def _load_ciks(self, session) -> None:
        if self.ciks:
            return
        try:
            if time.time() - self.cache.stat().st_mtime < 7 * 86400:
                self.ciks = {k: int(v) for k, v in json.loads(self.cache.read_text(encoding="utf-8")).items()}
                return
        except (OSError, ValueError):
            pass
        st, js = await _get_json(session, SEC_TICKERS, headers=self._ua())
        if st == 200 and isinstance(js, dict):
            self.ciks = {str(v["ticker"]).upper(): int(v["cik_str"]) for v in js.values() if "ticker" in v}
            try:
                self.cache.write_text(json.dumps(self.ciks), encoding="utf-8")
            except OSError:
                pass
        else:
            self.error = f"SEC 종목표 {st}"

    async def recent(self, session, ticker: str, now: datetime, days: int = 2) -> list[dict]:
        if not self.ready:
            return []
        await self._load_ciks(session)
        cik = self.ciks.get(ticker.upper().replace(".", "-"))
        if not cik:
            return []
        st, js = await _get_json(session, SEC_SUBMIT.format(cik=cik), headers=self._ua())
        if st != 200 or not isinstance(js, dict):
            self.error = f"SEC {st}"
            return []
        rec = (js.get("filings") or {}).get("recent") or {}
        since = (now.astimezone(timezone.utc) - timedelta(days=days)).date().isoformat()
        out = []
        for form, d, acc, desc in zip(rec.get("form", []), rec.get("filingDate", []), rec.get("accessionNumber", []),
                                      rec.get("primaryDocDescription", [])):
            if d < since:
                break
            if form not in SEC_FORMS:
                continue
            out.append({"src": "공시", "id": f"sec:{acc}", "title": f"{form} {desc or ''}".strip(), "t": d,
                        "link": f"https://www.sec.gov/Archives/edgar/data/{cik}/{acc.replace('-', '')}/"})
        self.error = ""
        return out[:8]
