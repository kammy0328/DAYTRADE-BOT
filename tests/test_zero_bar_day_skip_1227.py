"""12-26 PC(1.1.187) 기록: 국내 묶음마다 '모자란 날 703개를 받음 … 적지 않은 까닭: 받아도 봉 0개 703' (07:16 · 09:06 · 12-27 05:36).
토스가 분봉을 하나도 주지 않는 (종목, 날짜) 는 '봉이 하나라도 있는 날만 그대로로 적는다' 규칙 때문에 영영 적히지 않아,
묶음을 만들 때마다 703번(약 70초)을 다시 받았다. → 장이 끝난 뒤 두 번 연달아 받아도 봉 0개였던 날은 '그대로'로 적어
THIN_RETRY_S 동안 건너뛴다. 한 번만 0개였던 날은 적지 않는다 (잠깐 비어 온 답을 믿지 않음)."""
import logging

from backtest import toss_dataset as TD
from tests.test_dataset_refetch_1226 import _cli, _setup


async def test_zero_bar_days_are_skipped_after_two_empty_fetches(tmp_path, monkeypatch, caplog):
    TD._THIN_LOGGED.clear()
    TD._ZERO_SEEN.clear()
    s, days, syms, clock = _setup(tmp_path, monkeypatch, n_syms=60)
    dlog, mlog = [], []
    empty = set(syms[:5])                     # 토스가 분봉을 하나도 주지 않는 종목
    asked: list = []

    def cli():
        c = _cli(days, syms, dlog, mlog)
        orig = c.get_candles_1m

        async def fake(sym, n, before=None):
            if sym in empty:
                asked.append(sym)
                return []
            return await orig(sym, n, before)
        c.get_candles_1m = fake
        return c

    async def build():
        asked.clear()
        caplog.clear()
        with caplog.at_level(logging.INFO, logger="dataset"):
            ds = await TD.build_from_toss(s, "KR", 4, top_n=60, progress=lambda *_: None, cli=cli())
        ds.close()
        return list(asked)

    first = await build()
    assert first, "처음에는 빈 종목도 받아 본다"
    second = await build()
    assert second, "한 번 0개였던 것만으로는 건너뛰지 않는다 (두 번째에도 받아 본다)"
    third = await build()
    assert third == [], f"두 번 연달아 0개였던 날은 건너뛰어야 한다 (받은 것: {sorted(set(third))})"
    TD._THIN_LOGGED.clear()
    TD._ZERO_SEEN.clear()
    TD._DAILY.clear()


async def test_zero_once_then_bars_appear_is_not_marked(tmp_path, monkeypatch):
    TD._THIN_LOGGED.clear()
    TD._ZERO_SEEN.clear()
    s, days, syms, clock = _setup(tmp_path, monkeypatch, n_syms=60)
    dlog, mlog = [], []
    state = {"empty": True}
    target = syms[0]
    asked: list = []

    def cli():
        c = _cli(days, syms, dlog, mlog)
        orig = c.get_candles_1m

        async def fake(sym, n, before=None):
            if sym == target:
                asked.append(sym)
                if state["empty"]:
                    return []
            return await orig(sym, n, before)
        c.get_candles_1m = fake
        return c

    async def build():
        asked.clear()
        ds = await TD.build_from_toss(s, "KR", 4, top_n=60, progress=lambda *_: None, cli=cli())
        ds.close()
        return list(asked)

    assert await build()                      # 처음: 0개
    state["empty"] = False                    # 다음에는 봉이 들어온다 → 정상 날이 되어 더 받을 것이 없다
    assert await build()
    assert not any((target, d) in TD._ZERO_SEEN for d in days) and \
        not any(k[1] == target for k in TD._ZERO_SEEN), "봉이 들어온 날은 0개 기억에서 지운다"
    TD._THIN_LOGGED.clear()
    TD._ZERO_SEEN.clear()
    TD._DAILY.clear()
