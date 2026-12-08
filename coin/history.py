"""코인 탭 전략 조정용 4년 기록: 바이낸스 공개 기록 파일(data.binance.vision, 키 필요 없음)에서 받아 PC 에 쌓는다.

- 시간봉: 선물 USDT-M 1시간봉 (월 파일, 이번 달은 일 파일)
- 개인 계좌 롱/숏 비율: 선물 metrics 일 파일 (5분) → 그 시간 마지막 값
- 펀딩비: 월 파일
처음 한 번은 코인당 1,400개 남짓 파일을 받는다 (몇 분). 그 뒤로는 새 날짜만.
"""
from __future__ import annotations

import asyncio
import io
import json
import logging
import ssl
import zipfile
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import aiohttp

log = logging.getLogger("coin")
V = "https://data.binance.vision/data/futures/um"
START = date(2023, 1, 1)


class History:
    def __init__(self, data_dir: Path, coin: str):
        self.coin = coin
        self.sym = f"{coin}USDT"
        self.path = Path(data_dir) / f"coin_hist_{coin.lower()}.json"
        self.k: dict[int, list[float]] = {}          # 시각 → [o, h, l, c]
        self.ratio: dict[int, float] = {}            # 정시 → 그 시간 마지막 비율
        self.fund: dict[int, float] = {}
        self.done_months: set[str] = set()           # 시간봉·펀딩비 월 파일을 다 받은 달
        self.done_days: set[str] = set()             # metrics 를 받은 날
        self._load()

    def _load(self) -> None:
        try:
            st = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        self.k = {int(t): v for t, v in st.get("k", {}).items()}
        self.ratio = {int(t): float(v) for t, v in st.get("ratio", {}).items()}
        self.fund = {int(t): float(v) for t, v in st.get("fund", {}).items()}
        self.done_months = set(st.get("months", []))
        self.done_days = set(st.get("days", []))

    def save(self) -> None:
        try:
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps({"k": self.k, "ratio": self.ratio, "fund": self.fund, "months": sorted(self.done_months),
                                       "days": sorted(self.done_days)}), encoding="utf-8")
            tmp.replace(self.path)
        except OSError as e:
            log.warning("코인 기록 저장 실패: %s", e)

    # ------------------------------------------------------------------ 받기
    async def _zip(self, s: aiohttp.ClientSession, url: str) -> list[str] | None:
        for i in range(3):
            try:
                async with s.get(url) as r:
                    if r.status == 404:
                        return None
                    if r.status != 200:
                        await asyncio.sleep(1 + i)
                        continue
                    raw = await r.read()
                z = zipfile.ZipFile(io.BytesIO(raw))
                return z.read(z.namelist()[0]).decode().splitlines()
            except (aiohttp.ClientError, asyncio.TimeoutError, zipfile.BadZipFile):
                await asyncio.sleep(1 + i)
        return None

    def _klines(self, lines: list[str]) -> None:
        for line in lines:
            q = line.split(",")
            if q and q[0].isdigit():
                self.k[int(q[0]) // 1000] = [float(q[1]), float(q[2]), float(q[3]), float(q[4])]

    async def update(self, progress=lambda *_: None) -> int:
        """새로 받을 것만 받는다. 받은 파일 수를 돌려준다."""
        today = datetime.now(timezone.utc).date()
        months, m = [], START.replace(day=1)
        while m < today.replace(day=1):
            months.append(m.strftime("%Y-%m"))
            m = (m + timedelta(days=32)).replace(day=1)
        need_m = [x for x in months if x not in self.done_months]
        cur_days = [(today.replace(day=1) + timedelta(days=i)).isoformat() for i in range((today - today.replace(day=1)).days)]
        days_all = [(START + timedelta(days=i)).isoformat() for i in range((today - START).days)]
        need_d = [d for d in days_all if d not in self.done_days]
        n = 0
        ctx = ssl.create_default_context()
        sem = asyncio.Semaphore(8)
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=40), trust_env=True,
                                         connector=aiohttp.TCPConnector(ssl=ctx, limit=8),
                                         headers={"User-Agent": "Mozilla/5.0 daytrade-bot"}) as s:
            async def month(mo: str):
                nonlocal n
                async with sem:
                    kl = await self._zip(s, f"{V}/monthly/klines/{self.sym}/1h/{self.sym}-1h-{mo}.zip")
                    fr = await self._zip(s, f"{V}/monthly/fundingRate/{self.sym}/{self.sym}-fundingRate-{mo}.zip")
                if kl is not None:
                    self._klines(kl)
                    n += 1
                for line in fr or []:
                    q = line.split(",")
                    if q and q[0].isdigit():
                        self.fund[int(q[0]) // 1000 // 3600 * 3600] = float(q[2])
                if kl is not None:
                    self.done_months.add(mo)

            async def day_k(d: str):
                async with sem:
                    kl = await self._zip(s, f"{V}/daily/klines/{self.sym}/1h/{self.sym}-1h-{d}.zip")
                if kl:
                    self._klines(kl)

            async def day_m(d: str):
                nonlocal n
                async with sem:
                    lines = await self._zip(s, f"{V}/daily/metrics/{self.sym}/{self.sym}-metrics-{d}.zip")
                if lines is None:
                    if d < (today - timedelta(days=3)).isoformat():
                        self.done_days.add(d)            # 오래된 날인데 없음 → 다시 찾지 않음
                    return
                last: dict[int, tuple[int, float]] = {}
                for line in lines[1:]:
                    q = line.split(",")
                    try:
                        ts = int(datetime.strptime(q[0], "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc).timestamp())
                        v = float(q[6])
                    except (ValueError, IndexError):
                        continue
                    h = ts // 3600 * 3600
                    if ts >= last.get(h, (0, 0.0))[0]:
                        last[h] = (ts, v)
                for h, (_, v) in last.items():
                    if v > 0:
                        self.ratio[h] = v
                self.done_days.add(d)
                n += 1
            await asyncio.gather(*(month(x) for x in need_m))
            await asyncio.gather(*(day_k(d) for d in cur_days))
            for i in range(0, len(need_d), 200):          # 200일씩: 중간에 끊겨도 받은 만큼은 남는다
                await asyncio.gather(*(day_m(d) for d in need_d[i:i + 200]))
                progress(f"{self.coin} 롱숏 비율 기록 {min(i + 200, len(need_d))}/{len(need_d)}일")
                self.save()
        self.save()
        return n

    # ------------------------------------------------------------------ 꺼내기
    def series(self) -> tuple[list[int], list[float], list[float], list[float], list[float], list[float | None], list[float]]:
        """(시각, 시가, 고가, 저가, 종가, 비율, 시간당 펀딩비) — 시간봉이 있는 시간만."""
        from coin.strategies import hourly_funding
        t = sorted(self.k)
        o = [self.k[x][0] for x in t]
        h = [self.k[x][1] for x in t]
        lo = [self.k[x][2] for x in t]
        c = [self.k[x][3] for x in t]
        r = [self.ratio.get(x) for x in t]
        return t, o, h, lo, c, r, hourly_funding(t, self.fund)
