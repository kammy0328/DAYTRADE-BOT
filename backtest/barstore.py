"""분봉을 가볍게 들고, 캐시 DB 에서 그날 계산에 필요한 날만 읽는다 (12-26).

왜: 조합 탐색이 쓰는 시세 묶음이 PC 에서 6.2GB 였다. 봉 하나를 dict 로 들면 400바이트, 종목별 색인까지 525바이트인데
한 번이라도 유니버스에 든 종목(480여 개)의 62거래일 치(약 1,140만 봉)를 한꺼번에 올려 두었다.

그런데 리플레이는 하루씩 따로 계산하고(run_replay 가 날마다 새 설정·새 DB 로 replay_day 를 부른다), 하루 계산이 읽는 것은
  - 그날 볼 종목의 그날 분봉
  - 앞의 며칠 분봉: 상대 거래량 기준(scanner.rvol_lookback_days = 5일)과 장 초반 '최근 200봉' 조회
  - 앞의 16일 일봉 값(ATR·전일 종가): 분봉에서 뽑은 시·고·저·종가
뿐이다. 그래서
  1) 봉을 열(array) 단위로 든다: 봉 하나에 약 64바이트 (시·고·저·종·거래량·누적 2개, 시각은 종목끼리 같은 객체를 같이 씀)
  2) (종목, 날짜) 조각을 필요할 때 캐시 DB 에서 읽고, 오래 안 쓴 조각은 내려놓는다
읽는 값은 예전과 같다 (같은 캐시의 같은 구간). tests/test_barstore_1226.py 가 예전 방식과 계산 결과가 같은지 대조한다.

예전과 다른 점 한 가지: 새로 받은 날도 '정규장 구간 [개장, 개장+391분)' 줄만 쓴다. 예전에는 방금 받은 날에 한해 그 날짜의 줄을
전부 썼고(구간 밖 줄이 있었다면 그것까지), 다음 계산부터는 구간 안 줄만 썼다. 이제 처음부터 같은 기준이다.
"""
from __future__ import annotations

import bisect
import sqlite3
import threading
from array import array
from collections import OrderedDict
from datetime import date, datetime, timedelta

from core.bar_label import to_raw, to_start

PREV_DAYS = 5          # 그날 계산이 읽는 앞의 날 수 (scanner.rvol_lookback_days). 설정이 더 크면 replay_day 가 늘린다
PREV_BARS = 400        # 앞의 봉 수: 분봉 조회는 한 번에 200개, 장 초반 준비가 두 번 이어 받는다
CAP_BARS = 2_500_000   # 메모리에 두는 봉 수 상한 (재 보니 봉 하나 77바이트 → 약 190MB). 최근 10거래일 구간(약 200만 봉)을 올려 둔 채 여러 조합을 돌릴 수 있다
FULL_DAY = 300         # 이만큼 있으면 그날 분봉을 다 받은 것으로 본다 (예전 _cached_bars 와 같은 기준)


class DayBars:
    """한 종목의 하루치 분봉 (열 단위). cum_* 는 그날 안에서의 누적."""
    __slots__ = ("day", "ts", "o", "h", "l", "c", "v", "cum_amt", "cum_vol")

    def __init__(self, day: date, ts: list, o, h, l, c, v):
        self.day, self.ts = day, ts
        self.o, self.h, self.l, self.c, self.v = o, h, l, c, v
        ca, cv = array("d"), array("d")
        acc = vol = 0.0
        for i in range(len(ts)):
            acc += c[i] * v[i]
            vol += v[i]
            ca.append(acc)
            cv.append(vol)
        self.cum_amt, self.cum_vol = ca, cv

    def __len__(self) -> int:
        return len(self.ts)

    def ohlc(self) -> tuple:
        return (self.o[0], max(self.h), min(self.l), self.c[-1])


class Series:
    """종목 하나의 시간순 봉 (여러 날) + 그날 안 누적 거래대금·거래량 + 날짜별 시·고·저·종가.

    리플레이 시세 재생기(ReplayMarket)가 쓰는 모양. 예전에는 봉마다 dict 를 들고 by_time(dict)·cum(list) 색인을 따로 만들었다.
    만드는 길은 둘: dict 목록(테스트·도구·지수 분봉), 또는 BarStore 가 주는 하루치 조각들."""
    __slots__ = ("ts", "o", "h", "l", "c", "v", "cum_amt", "cum_vol", "day_close", "day_ohlc", "_dates", "_ohlc")

    def __init__(self, bars: list | None = None):
        self.ts: list = []
        self.o, self.h, self.l, self.c, self.v = (array("d") for _ in range(5))
        self.cum_amt, self.cum_vol = array("d"), array("d")
        self.day_close: dict = {}
        self.day_ohlc: dict = {}
        self._dates = None                 # BarStore 로 만든 경우: 그날까지 봉이 있는 날짜 전부 (창 밖의 날 포함)
        self._ohlc = None                  # 날짜 → (시, 고, 저, 종)
        acc = vol = 0.0
        cur = None
        for b in bars or ():
            t = b["t"]
            d = t.date()
            if d != cur:
                acc, vol, cur = 0.0, 0.0, d
            acc += b["c"] * b["v"]
            vol += b["v"]
            self.ts.append(t)
            self.o.append(b["o"]); self.h.append(b["h"]); self.l.append(b["l"]); self.c.append(b["c"]); self.v.append(b["v"])
            self.cum_amt.append(acc)
            self.cum_vol.append(vol)
            self.day_close[d] = b["c"]
            x = self.day_ohlc.get(d)
            if x is None:
                self.day_ohlc[d] = [b["o"], b["h"], b["l"], b["c"]]
            else:
                x[1] = max(x[1], b["h"]); x[2] = min(x[2], b["l"]); x[3] = b["c"]

    @classmethod
    def from_chunks(cls, chunks: list, dates: list, ohlc) -> "Series":
        """chunks: 시간순 DayBars 들 (창 안의 날). dates: 그날까지 봉이 있는 날짜 전부. ohlc(날짜) → (시, 고, 저, 종)."""
        s = cls()
        for ch in chunks:
            s.ts += ch.ts
            s.o.extend(ch.o); s.h.extend(ch.h); s.l.extend(ch.l); s.c.extend(ch.c); s.v.extend(ch.v)
            s.cum_amt.extend(ch.cum_amt); s.cum_vol.extend(ch.cum_vol)
        s._dates, s._ohlc = dates, ohlc
        return s

    def __len__(self) -> int:
        return len(self.ts)

    def __bool__(self) -> bool:            # 봉이 없어도 '있는 종목'으로 친다 (예전 _Series 와 같게: 객체는 늘 참)
        return True

    def last_idx_before(self, t: datetime) -> int:
        return bisect.bisect_left(self.ts, t) - 1

    def index_at(self, t: datetime) -> int:
        """시각이 t 인 봉의 자리, 없으면 -1. 같은 시각이 둘이면 뒤의 것 (예전 by_time dict 와 같게)."""
        i = bisect.bisect_right(self.ts, t) - 1
        return i if i >= 0 and self.ts[i] == t else -1

    def bar(self, i: int) -> dict:
        return {"t": self.ts[i], "o": self.o[i], "h": self.h[i], "l": self.l[i], "c": self.c[i], "v": self.v[i]}

    def rows(self, a: int, b: int) -> list[dict]:
        return [self.bar(i) for i in range(max(0, a), min(b, len(self.ts)))]

    def daily(self, day: date, count: int) -> list[tuple]:
        """day 까지 봉이 있는 날짜 중 마지막 count 개의 (날짜, 시, 고, 저, 종)."""
        if self._dates is None:
            days = sorted(d for d in self.day_close if d <= day)[-count:]
            return [(d, *self.day_ohlc[d]) for d in days]
        i = bisect.bisect_right(self._dates, day)
        return [(d, *self._ohlc(d)) for d in self._dates[max(0, i - count):i]]


class BarStore:
    """캐시 DB(candles_cache)의 1분봉을 (종목, 날짜) 조각으로 읽어 준다. 스레드·프로세스 어디서 써도 된다 (읽기 전용 연결을 따로 연다)."""

    def __init__(self, path: str, tz_key: str, open_hm: str, days: list, cap_bars: int = CAP_BARS):
        self.path, self.tz_key, self.open_hm = str(path), tz_key, open_hm
        self.days = sorted(days)
        self.cap_bars = cap_bars
        self.prev_days, self.prev_bars = PREV_DAYS, PREV_BARS
        self._init_runtime()

    def _init_runtime(self) -> None:
        from core.tz import get_tz
        self._tz = get_tz(self.tz_key)
        self._oh, self._om = (int(x) for x in self.open_hm.split(":"))
        self._lock = threading.RLock()
        self._conn = None
        self._chunks: OrderedDict = OrderedDict()      # (종목, 날짜) → DayBars | None, 최근에 쓴 것이 뒤
        self._n_bars = 0
        self._count: dict = {}                         # (종목, 날짜) → 구간 안 줄 수
        self._ohlc: dict = {}                          # (종목, 날짜) → (시, 고, 저, 종)
        self._dates: dict = {}                         # 종목 → 봉이 있는 날짜들 (정렬)
        self._ts: dict = {}                            # 시각 글자 → datetime (종목끼리 같은 객체를 쓴다)
        self.loads = 0                                 # DB 에서 읽은 조각 수 (테스트·기록용)

    # 다른 프로세스로 넘길 때는 자리(경로·날짜)만 넘기고, 받은 쪽이 다시 연다
    def __getstate__(self) -> dict:
        return {"path": self.path, "tz_key": self.tz_key, "open_hm": self.open_hm, "days": self.days,
                "cap_bars": self.cap_bars, "prev_days": self.prev_days, "prev_bars": self.prev_bars}

    def __setstate__(self, st: dict) -> None:
        self.__dict__.update(st)
        self._init_runtime()

    # ------------------------------------------------------------------ DB
    def _db(self):
        if self._conn is None:
            self._conn = sqlite3.connect(self.path, check_same_thread=False, timeout=30)
        return self._conn

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                try:
                    self._conn.close()
                finally:
                    self._conn = None
            self._chunks.clear()
            self._n_bars = 0

    def __del__(self):                      # 닫는 것을 잊어도 연결(파일 손잡이)을 남기지 않는다
        try:
            if self.__dict__.get("_conn") is not None:
                self._conn.close()
        except Exception:  # noqa: BLE001
            pass

    def span(self, day: date) -> tuple[str, str]:
        """그날 정규장 구간 (toss_dataset._day_span 과 같은 봉들). 캐시의 시각은 봉이 끝난 때라 1분 뒤 글자다 (core/bar_label.py)."""
        start = datetime.combine(day, datetime.min.time(), tzinfo=self._tz).replace(hour=self._oh, minute=self._om)
        return to_raw(start).isoformat(), to_raw(start + timedelta(minutes=391)).isoformat()

    def forget(self, symbol: str) -> None:
        """그 종목의 분봉을 새로 받아 캐시가 바뀌었을 때."""
        with self._lock:
            for k in [k for k in self._chunks if k[0] == symbol]:
                ch = self._chunks.pop(k)
                self._n_bars -= len(ch) if ch is not None else 0
            for d in (self._count, self._ohlc):
                for k in [k for k in d if k[0] == symbol]:
                    del d[k]
            self._dates.pop(symbol, None)

    # ------------------------------------------------------------------ 줄 수 · 날짜
    def count(self, symbol: str, day: date) -> int:
        k = (symbol, day)
        n = self._count.get(k)
        if n is None:
            a, b = self.span(day)
            with self._lock:               # 적는 것도 잠금 안에서: forget 이 다른 스레드에서 이 표를 훑는 중일 수 있다
                n = self._db().execute("SELECT COUNT(*) FROM candles_cache WHERE symbol=? AND interval='1m' AND ts>=? AND ts<?",
                                       (symbol, a, b)).fetchone()[0]
                self._count[k] = n
        return n

    def missing(self, symbol: str) -> list:
        """분봉을 다 받지 못한 날 (예전 _cached_bars 의 '새로 받아야 할 날짜들')."""
        return [d for d in self.days if self.count(symbol, d) < FULL_DAY]

    def dates(self, symbol: str) -> list:
        ds = self._dates.get(symbol)
        if ds is None:
            ds = self._dates[symbol] = [d for d in self.days if self.count(symbol, d) > 0]
        return ds

    # ------------------------------------------------------------------ 조각
    def chunk(self, symbol: str, day: date):
        k = (symbol, day)
        with self._lock:
            if k in self._chunks:
                self._chunks.move_to_end(k)
                return self._chunks[k]
            a, b = self.span(day)
            rows = self._db().execute("SELECT ts,o,h,l,c,v FROM candles_cache WHERE symbol=? AND interval='1m' AND ts>=? AND ts<? "
                                      "ORDER BY ts", (symbol, a, b)).fetchall()
            self.loads += 1
            ch = None
            if rows:
                tsc = self._ts
                ts: list = []
                o, h, l, c, v = (array("d") for _ in range(5))
                for r in rows:
                    if None in r:
                        continue                              # 값이 빈 줄은 쓰지 않는다
                    t = tsc.get(r[0])
                    if t is None:
                        t = tsc[r[0]] = to_start(datetime.fromisoformat(r[0]))
                    ts.append(t)
                    o.append(r[1]); h.append(r[2]); l.append(r[3]); c.append(r[4]); v.append(r[5])
                if ts:
                    ch = DayBars(day, ts, o, h, l, c, v)
                    self._ohlc[k] = ch.ohlc()
            self._count.setdefault(k, len(rows))
            self._chunks[k] = ch
            self._n_bars += len(ch) if ch is not None else 0
            while self._n_bars > self.cap_bars and len(self._chunks) > 1:
                _, old = self._chunks.popitem(last=False)     # 가장 오래 안 쓴 조각부터 내려놓는다
                self._n_bars -= len(old) if old is not None else 0
            return ch

    def ohlc(self, symbol: str, day: date) -> tuple:
        """그날 분봉에서 뽑은 (시, 고, 저, 종). 조각을 올리지 않고 DB 에서 바로 계산한다 (창 밖의 날 일봉 값용)."""
        k = (symbol, day)
        x = self._ohlc.get(k)
        if x is None:
            a, b = self.span(day)
            q = "FROM candles_cache WHERE symbol=?1 AND interval='1m' AND ts>=?2 AND ts<?3"
            with self._lock:
                r = self._db().execute(f"SELECT (SELECT o {q} ORDER BY ts LIMIT 1), MAX(h), MIN(l), "
                                       f"(SELECT c {q} ORDER BY ts DESC LIMIT 1) {q}", (symbol, a, b)).fetchone()
                x = self._ohlc[k] = tuple(r) if r and r[0] is not None else (0.0, 0.0, 0.0, 0.0)
        return x

    def rows(self, symbol: str) -> list[dict]:
        """그 종목의 전체 봉을 dict 목록으로 (지수 대용 ETF 처럼 몇 종목만, 전 기간이 필요할 때)."""
        out: list[dict] = []
        for d in self.dates(symbol):
            ch = self.chunk(symbol, d)
            if ch is not None:
                out += [{"t": ch.ts[i], "o": ch.o[i], "h": ch.h[i], "l": ch.l[i], "c": ch.c[i], "v": ch.v[i]}
                        for i in range(len(ch))]
        return out

    # ------------------------------------------------------------------ 그날 계산용 묶음
    def series(self, symbol: str, day: date):
        """day 를 계산할 때 이 종목에 대해 읽게 되는 것만 담은 Series. 봉이 하나도 없는 종목이면 None."""
        dates = self.dates(symbol)
        i = bisect.bisect_right(dates, day)
        upto = dates[:i]
        if not upto:
            return None
        prev = upto[:-1] if upto[-1] == day else upto
        take: list = []
        n = 0
        for d in reversed(prev):
            if len(take) >= self.prev_days and n >= self.prev_bars:
                break
            take.append(d)
            n += self.count(symbol, d)
        win = take[::-1] + ([day] if upto[-1] == day else [])
        chunks = [ch for ch in (self.chunk(symbol, d) for d in win) if ch is not None]
        return Series.from_chunks(chunks, upto, lambda d, s=symbol: self.ohlc(s, d))


class LazySeries:
    """ReplayMarket.series 자리에 끼우는 것: 종목을 처음 물을 때 그날용 Series 를 만든다."""

    def __init__(self, store: BarStore, known=None):
        self.store = store
        self.known = known                 # 이 묶음에 든 종목 (None 이면 캐시에 있는 종목 모두)
        self.day: date | None = None
        self._made: dict = {}

    def set_day(self, day: date | None) -> None:
        if day != self.day:
            self.day, self._made = day, {}

    def get(self, symbol: str, default=None):
        if symbol in self._made:
            s = self._made[symbol]
        elif self.known is not None and symbol not in self.known:
            s = None
        else:
            s = self._made[symbol] = self.store.series(symbol, self.day) if self.day is not None else None
        return default if s is None else s

    def __contains__(self, symbol: str) -> bool:
        return self.get(symbol) is not None

    def __getitem__(self, symbol: str):
        s = self.get(symbol)
        if s is None:
            raise KeyError(symbol)
        return s
