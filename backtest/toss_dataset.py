"""토스 API로 리플레이용 데이터셋 만들기 (사용자 PC에서, API 키 필요).

1) 전 종목 목록 (stocks/all, 보통주)  2) 종목별 일봉 → 날짜별 거래대금 상위 150 = 그날의 유니버스
3) 유니버스 종목의 1분봉 (날짜별 최대 2페이지)  4) 지수(국내: KOSPI/KOSDAQ, 미국: SPY/QQQ)
분봉은 SQLite 캐시(candles_cache)에 저장돼 다음 실행부터는 새 날짜만 받는다.
호출 수: 국내 약 2,500(일봉) + 150×일수×2(분봉). 레이트 리미터가 토스 한도의 80%로 조절한다.
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta

from backtest.market_replay import ReplayDataset
from broker.base_client import BrokerError
from broker.toss_client import TossClient
from storage.logger_db import LoggerDB

MARKETS_OF = {"KR": ("KOSPI", "KOSDAQ"), "US": ("NYSE", "NASDAQ", "AMEX")}



INDEX_PROXY = {"KOSPI": "069500", "KOSDAQ": "229200"}   # KODEX 200 · KODEX 코스닥150


def proxy_index_bars(bars: dict, prev_close: dict, ipc: dict, days: list) -> dict[str, list[dict]]:
    """지수 분봉 대용: 지수 ETF 분봉 × (지수 전일 종가 / ETF 전일 종가). 등락률과 이평 위치가 지수와 거의 같다."""
    out: dict[str, list[dict]] = {}
    for ix, etf in INDEX_PROXY.items():
        rows = []
        by_day: dict = {}
        for b in bars.get(etf) or []:
            by_day.setdefault(b["t"].date(), []).append(b)
        for d in days:
            ip, ep = ipc.get((ix, d)), prev_close.get((etf, d))
            if not ip or not ep:
                continue
            k = ip / ep
            rows += [{"t": b["t"], "o": b["o"] * k, "h": b["h"] * k, "l": b["l"] * k, "c": b["c"] * k, "v": 0.0}
                     for b in by_day.get(d, [])]
        out[ix] = rows
    return out

async def build_from_toss(settings, market: str, n_days: int, top_n: int = 150, progress=print,
                          cli: TossClient | None = None, include_today: bool = False) -> ReplayDataset:
    """cli 를 넘기면 실행 중인 엔진의 클라이언트를 같이 쓴다 (토큰은 클라이언트당 1개만 유효하므로 새로 만들면 안 됨)."""
    own = cli is None
    if own:
        cli = TossClient(settings, trading_enabled=False)
        await cli.start()
    db = LoggerDB(settings.db_path.replace(".sqlite3", "_cache.sqlite3"), "cache")
    tz = settings.profile.tz
    try:
        syms: dict[str, str] = {}
        for ex in MARKETS_OF[market]:
            res = await cli._request("GET", "/api/v1/stocks/all", "STOCK_ALL",
                                     params={"market": ex, "securityType": "STOCK", "commonShare": "true"})
            for r in res or []:
                if "스팩" not in r.get("name", "") and "ACQUISITION" not in r.get("name", "").upper():
                    syms[r["symbol"]] = r.get("name", r["symbol"])
        progress(f"종목 {len(syms)}개 일봉 조회 중")
        daily: dict[str, list[dict]] = {}
        sem = asyncio.Semaphore(8)

        async def fd(s):
            async with sem:
                try:
                    daily[s] = await cli.get_daily_candles(s, n_days + 20)
                except BrokerError:
                    pass
        await asyncio.gather(*(fd(s) for s in syms))
        all_days = sorted({c["t"].date() for v in daily.values() for c in v})
        today = datetime.now(tz).date()
        days = [d for d in all_days if d < today or (include_today and d == today)][-n_days:]
        universe, prev_close = {}, {}
        for d in days:
            vals = []
            for s, rows in daily.items():
                for a, b in zip(rows, rows[1:]):
                    if b["t"].date() == d:
                        prev_close[(s, d)] = a["c"]
                        vals.append((b["c"] * b["v"], s))
            vals.sort(reverse=True)
            universe[d] = [s for _, s in vals[:top_n]]
        # 하락장 인버스 ETF: 순위(유니버스)에는 넣지 않고 분봉·전일 종가만 받아 둔다
        extra = sorted(set(settings.regime.inverse_symbols or []) | set(settings.regime.bull_symbols or [])
                       | set(INDEX_PROXY.values()) if market == "KR" else set(settings.regime.inverse_symbols or []))   # 지수 대용·상승장 후보용 ETF
        for s in extra:
            try:
                rows = await cli.get_daily_candles(s, n_days + 20)
            except BrokerError:
                rows = []
            for a, b in zip(rows, rows[1:]):
                if b["t"].date() in days:
                    prev_close[(s, b["t"].date())] = a["c"]
            syms.setdefault(s, s)
        need = sorted({s for v in universe.values() for s in v} | ({"SPY", "QQQ"} if market == "US" else set())
                      | set(extra))
        progress(f"{len(days)}거래일, 분봉 대상 {len(need)}종목")
        bars: dict[str, list[dict]] = {}
        oh, om = (int(x) for x in settings.profile.open_hm.split(":"))

        async def fm(s):
            out = []
            for d in days:
                start = datetime.combine(d, datetime.min.time(), tzinfo=tz).replace(hour=oh, minute=om)
                end = start + timedelta(minutes=391)
                cached = db.cached_candles(s, "1m", start.isoformat(), end.isoformat())
                if len(cached) >= 300:
                    out += [{"t": datetime.fromisoformat(c["ts"]), "o": c["o"], "h": c["h"], "l": c["l"],
                             "c": c["c"], "v": c["v"]} for c in cached]
                    continue
                got, before = [], end
                async with sem:
                    for _ in range(3):
                        try:
                            chunk = [c for c in await cli.get_candles_1m(s, 200, before=before) if c["t"].date() == d]
                        except BrokerError:
                            break
                        if not chunk:
                            break
                        got = chunk + got
                        if chunk[0]["t"] <= start:
                            break
                        before = chunk[0]["t"] - timedelta(minutes=1)
                db.cache_candles(s, "1m", [(c["t"].isoformat(), c["o"], c["h"], c["l"], c["c"], c["v"]) for c in got])
                out += got
            bars[s] = sorted(out, key=lambda b: b["t"])
        await asyncio.gather(*(fm(s) for s in need))
        ib, ipc = {}, {}
        if market == "KR":
            for ix in ("KOSPI", "KOSDAQ"):
                dd = await cli._request("GET", f"/api/v1/market-indicators/{ix}/candles", "MARKET_INDICATOR_CHART",
                                        params={"interval": "1d", "count": n_days + 5})
                from broker.toss_client import _candles
                rows = _candles(dd, tz)
                for a, b in zip(rows, rows[1:]):
                    ipc[(ix, b["t"].date())] = a["c"]
            # 토스는 지수 분봉을 최근분만 준다 → 지수 ETF 분봉을 전일 종가 비율로 맞춰 지수 흐름을 만든다
            # (없으면 리플레이 시장 필터가 지수 가격 0 을 -100% 급락으로 읽어 하루 종일 잠겼다)
            ib = proxy_index_bars(bars, prev_close, ipc, days)
            # 앱이 장중에 쌓아 둔 실제 지수 분봉이 있는 날은 그것을 쓴다 (engine._cache_index_bars)
            oh2, om2 = (int(x) for x in settings.profile.open_hm.split(":"))
            for ix in ib:
                real_days = {}
                for d in days:
                    start = datetime.combine(d, datetime.min.time(), tzinfo=tz).replace(hour=oh2, minute=om2)
                    got = db.cached_candles(f"IDX:{ix}", "1m", start.isoformat(), (start + timedelta(minutes=391)).isoformat())
                    if len(got) >= 300:
                        real_days[d] = [{"t": datetime.fromisoformat(c["ts"]), "o": c["o"], "h": c["h"], "l": c["l"],
                                         "c": c["c"], "v": c["v"]} for c in got]
                if real_days:
                    ib[ix] = sorted([b for b in ib[ix] if b["t"].date() not in real_days]
                                    + [b for v in real_days.values() for b in v], key=lambda b: b["t"])
                progress(f"{ix}: 실제 지수 분봉 {len(real_days)}일 · ETF 대용 {len(days) - len(real_days)}일")
        names = {s: syms.get(s, s) for s in need}
        try:
            gone = db.prune_candles(130)          # 캐시가 끝없이 커지지 않게 (12-08: 하루에 약 300MB 늘었음)
            if gone:
                progress(f"오래된 분봉 캐시 {gone:,}줄 정리")
        except Exception:  # noqa: BLE001
            pass
        return ReplayDataset(bars, prev_close, names, universe, ib, ipc)
    finally:
        db.close()
        if own:
            await cli.close()
