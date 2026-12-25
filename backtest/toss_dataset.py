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
KR_INVERSE_EXTRA = {"114800", "251340"}   # KODEX 인버스 · KODEX 코스닥150선물인버스 (후보 'ext2_kqinv' 용, 12-10)

# 같은 날 같은 시장 전 종목 일봉은 한 번만 받는다 (메인 단타 계산 뒤 이어서 도는 동전주 탭 계산이 다시 받지 않게)
_DAILY: dict[tuple, tuple] = {}          # (시장, 날짜) → (받은 시각, 받은 일봉 수, 종목, 일봉)
_DAILY_TTL = 2 * 3600                    # 메모리를 오래 잡지 않게 (미국 전 종목 일봉은 100MB 가 넘을 수 있다)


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

async def _fetch_daily(cli, market: str, n_days: int, progress=lambda *_: None) -> tuple[dict, dict]:
    """전 종목(보통주, 스팩 제외) 목록과 일봉."""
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
    return syms, daily


US_INVERSE_EXTRA = {"SH", "PSQ"}   # 미국 인버스 후보 (S&P500 · 나스닥 1배) 분봉을 함께 받아 둔다


async def _investor(cli, syms: list[str], days: list, progress=lambda *_: None) -> dict:
    """리플레이 종목의 날짜별 기관 순매수 (12-14 '기관 5일 순매수' 후보 검증용). data/investor_kr.json 에 모아 두고
    모자란 종목만 받는다. 받지 못하면 빈 값 (그 종목은 후보에서 '확인 전'으로 걸러진다)."""
    import json as _json
    from config.settings import DATA_DIR as _DD
    if not hasattr(cli, "get_investor_history") or not days:
        return {}
    path = _DD / "investor_kr.json"
    try:
        cache = _json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        cache = {}
    first = (days[0] - timedelta(days=10)).isoformat()
    last = days[-1].isoformat()
    need = [s for s in syms if not (cache.get(s) and min(cache[s]) <= first and max(cache[s]) >= last)]
    sem = asyncio.Semaphore(3)
    n_days = len(days) + 10
    fails = [0]

    async def one(s):
        async with sem:
            try:
                got = await cli.get_investor_history(s, min(100, n_days + 5))
            except BrokerError:
                fails[0] += 1
                return
            if got:
                cache[s] = {**cache.get(s, {}), **got}
    if need:
        progress(f"기관 순매수 기록: {len(need)}종목 받기")
        await asyncio.gather(*(one(s) for s in need))
        keep = (days[0] - timedelta(days=200)).isoformat()
        cache = {s: {d: v for d, v in rows.items() if d >= keep} for s, rows in cache.items()}
        try:
            path.write_text(_json.dumps(cache, ensure_ascii=False), encoding="utf-8")
        except OSError:
            pass
    cov = sum(1 for s in syms if cache.get(s) and min(cache[s]) <= days[0].isoformat())
    progress(f"기관 순매수 기록: {cov}/{len(syms)}종목이 전 기간을 덮음 (실패 {fails[0]})")
    return {s: cache[s] for s in syms if s in cache}


def _plan_days(daily: dict, today, include_today: bool, n_days: int, top_n: int, band: tuple | None,
               min_amount: float) -> tuple[list, dict, dict]:
    """날짜 목록 · 날짜별 유니버스(그날 거래대금 상위) · 전일 종가. 작업 스레드에서 돈다.
    12-25: 이 계산(날짜 × 전 종목 × 일봉)과 아래 분봉 읽기를 화면·매매가 도는 루프에서 그대로 해서, 장외 전략 계산 때마다
    프로그램이 1~5분씩 멈췄다 ('PC 가 멈췄다가 깨어남' 경고·텔레그램 수신 오류·WebSocket 재연결의 원인).
    결과는 예전과 같다: 종목마다 일봉을 한 번만 훑어 날짜별로 모은다 (예전엔 날짜마다 전 종목 일봉을 다시 훑음)."""
    all_days = sorted({c["t"].date() for v in daily.values() for c in v})
    days = [d for d in all_days if d < today or (include_today and d == today)][-n_days:]
    want = set(days)
    vals: dict = {d: [] for d in days}
    prev_close: dict = {}
    for s, rows in daily.items():
        for a, b in zip(rows, rows[1:]):
            d = b["t"].date()
            if d not in want:
                continue
            prev_close[(s, d)] = a["c"]
            if band is not None and not (band[0] <= a["c"] <= band[1]):
                continue                  # 전일 종가 기준 (그날 값을 쓰면 미래를 보는 셈)
            if b["c"] * b["v"] < min_amount:
                continue
            vals[d].append((b["c"] * b["v"], s))
    universe = {}
    for d in days:
        vals[d].sort(reverse=True)
        universe[d] = [s for _, s in vals[d][:top_n]]
    return days, universe, prev_close


def _day_span(d, tz, oh: int, om: int) -> tuple:
    start = datetime.combine(d, datetime.min.time(), tzinfo=tz).replace(hour=oh, minute=om)
    return start, start + timedelta(minutes=391)


def _bar(c: dict) -> dict:
    return {"t": datetime.fromisoformat(c["ts"]), "o": c["o"], "h": c["h"], "l": c["l"], "c": c["c"], "v": c["v"]}


def _cached_bars(db, need: list, days: list, tz, oh: int, om: int) -> tuple[dict, dict]:
    """캐시에 있는 분봉 읽기 (작업 스레드에서). → (종목 → 봉 목록(시각순), 종목 → 캐시에 없어 새로 받아야 할 날짜들).
    종목 수백 개 × 수십 일 × 390봉이라 몇 분 걸릴 수 있어, 루프에서 하면 그동안 프로그램 전체가 멈춘다."""
    spans = [(d, *(x.isoformat() for x in _day_span(d, tz, oh, om))) for d in days]
    have: dict[str, list] = {}
    miss: dict[str, list] = {}
    for s in need:
        out: list = []
        for d, a, b in spans:
            cached = db.cached_candles(s, "1m", a, b)
            if len(cached) >= 300:
                out += [_bar(c) for c in cached]
            else:
                miss.setdefault(s, []).append(d)
        have[s] = out if s in miss else sorted(out, key=lambda x: x["t"])   # 새로 받을 날이 있으면 받은 뒤에 정렬
    return have, miss


def _real_index_bars(db, ib: dict, days: list, tz, oh: int, om: int) -> dict[str, int]:
    """앱이 장중에 쌓아 둔 실제 지수 분봉이 있는 날은 그것으로 바꾼다 (작업 스레드에서). → 지수별 실제 분봉 날 수."""
    n_real = {}
    for ix in ib:
        real_days = {}
        for d in days:
            start, end = _day_span(d, tz, oh, om)
            got = db.cached_candles(f"IDX:{ix}", "1m", start.isoformat(), end.isoformat())
            if len(got) >= 300:
                real_days[d] = [_bar(c) for c in got]
        if real_days:
            ib[ix] = sorted([b for b in ib[ix] if b["t"].date() not in real_days]
                            + [b for v in real_days.values() for b in v], key=lambda b: b["t"])
        n_real[ix] = len(real_days)
    return n_real


# 분봉 캐시 보관 일수 (달력 기준). 자동 판단·조합 탐색은 최근 60거래일(+여유 2~3일)을 쓴다. 63거래일은 연휴가 낀 철에
# 달력으로 97일까지 벌어지므로(2027년 추석 무렵, core/krx_days 로 계산) 90일로 줄이면 비교 기간의 앞머리가 잘린다 → 105일.
# 12-25 까지는 130일이라 캐시가 그만큼 더 커지고 있었다 (국내 2.1GB · 미국 2.3GB).
CACHE_KEEP_DAYS = 105


async def build_from_toss(settings, market: str, n_days: int, top_n: int = 150, progress=print,
                          cli: TossClient | None = None, include_today: bool = False,
                          band: tuple | None = None, min_amount: float = 0.0) -> ReplayDataset:
    """cli 를 넘기면 실행 중인 엔진의 클라이언트를 같이 쓴다 (토큰은 클라이언트당 1개만 유효하므로 새로 만들면 안 됨).
    band=(하한, 상한): 동전주 탭처럼 전일 종가가 그 가격대인 종목만 그날 유니버스에 넣는다 (min_amount: 그날 거래대금 하한)."""
    own = cli is None
    if own:
        cli = TossClient(settings, trading_enabled=False)
        await cli.start()
    src = settings.db_path
    if getattr(settings, "lane", ""):
        # 동전주 탭도 메인 단타의 분봉 캐시를 같이 쓴다 (같은 종목·지수 분봉을 두 번 받지 않게)
        from config.settings import DATA_DIR as _DD
        src = str(_DD / ("daytrade.sqlite3" if market == "KR" else f"daytrade_{market.lower()}.sqlite3"))
    db = LoggerDB(src.replace(".sqlite3", "_cache.sqlite3"), "cache")
    tz = settings.profile.tz
    try:
        import time as _time
        for k in [k for k, v in _DAILY.items() if _time.time() - v[0] >= _DAILY_TTL]:
            del _DAILY[k]
        key = (market, datetime.now(tz).date().isoformat())
        hit = _DAILY.get(key)
        if hit is not None and _time.time() - hit[0] < _DAILY_TTL and hit[1] >= n_days + 20:
            syms, daily = dict(hit[2]), dict(hit[3])
            progress(f"종목 {len(syms)}개 일봉: 오늘 받은 것 다시 씀")
        else:
            syms, daily = await _fetch_daily(cli, market, n_days, progress)
            for k in [k for k in _DAILY if k[0] == market]:
                del _DAILY[k]
            _DAILY[key] = (_time.time(), n_days + 20, dict(syms), dict(daily))
        sem = asyncio.Semaphore(8)
        today = datetime.now(tz).date()
        days, universe, prev_close = await asyncio.to_thread(_plan_days, daily, today, include_today, n_days, top_n,
                                                             band, min_amount)
        # 하락장 인버스 ETF: 순위(유니버스)에는 넣지 않고 분봉·전일 종가만 받아 둔다
        extra = sorted(set(settings.regime.inverse_symbols or []) | set(settings.regime.bull_symbols or [])
                       | set(INDEX_PROXY.values()) | KR_INVERSE_EXTRA if market == "KR"
                       else set(settings.regime.inverse_symbols or []) | US_INVERSE_EXTRA)   # 지수 대용·상승장 후보용 ETF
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
        # 캐시에 있는 분봉은 작업 스레드에서 한꺼번에 읽고, 없는 날만 아래에서 새로 받는다 (화면·매매 루프를 붙잡지 않게)
        have, miss = await asyncio.to_thread(_cached_bars, db, need, days, tz, oh, om)

        async def fm(s):
            out = have.pop(s, [])
            todo = miss.get(s)
            if not todo:
                bars[s] = out                         # 이미 시각순 (스레드에서 정렬함)
                return
            for d in todo:
                start, end = _day_span(d, tz, oh, om)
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
            ib = await asyncio.to_thread(proxy_index_bars, bars, prev_close, ipc, days)
            # 앱이 장중에 쌓아 둔 실제 지수 분봉이 있는 날은 그것을 쓴다 (engine._cache_index_bars)
            for ix, n_real in (await asyncio.to_thread(_real_index_bars, db, ib, days, tz, oh, om)).items():
                progress(f"{ix}: 실제 지수 분봉 {n_real}일 · ETF 대용 {len(days) - n_real}일")
        names = {s: syms.get(s, s) for s in need}
        try:
            # 캐시가 끝없이 커지지 않게 (12-08: 하루에 약 300MB 늘었음). 12-25: 이 정리는 표 전체(2GB 넘음)를 훑는데 시세 묶음을
            # 만들 때마다(하루 수십 번) 화면·매매 루프 안에서 돌았다 → 사용자 PC 에서 하루 13번 '1~5분 멈춤'. 하루 한 번만,
            # 그것도 작업 스레드에서 한다 (영상 작업 중인 디스크도 덜 건드림)
            if db.kv_get("candles_pruned") != today.isoformat():
                gone = await asyncio.to_thread(db.prune_candles, CACHE_KEEP_DAYS)
                db.kv_set("candles_pruned", today.isoformat())
                if gone:
                    progress(f"오래된 분봉 캐시 {gone:,}줄 정리")
        except Exception:  # noqa: BLE001
            pass
        inv = await _investor(cli, [s for s in need if s not in set(extra)], days, progress) if market == "KR" else {}
        return ReplayDataset(bars, prev_close, names, universe, ib, ipc, inv)
    finally:
        try:
            # 닫을 때 그동안 쓴 분봉을 파일에 합치는 일(WAL 정리)이 길 수 있어 이것도 루프 밖에서. 취소돼도 닫기는 끝까지 한다
            await asyncio.shield(asyncio.to_thread(db.close))
        finally:
            if own:
                await cli.close()
