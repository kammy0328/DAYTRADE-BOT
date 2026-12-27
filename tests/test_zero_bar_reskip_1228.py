"""12-28 PC(1.1.188) 기록: 봉 0개인 날 건너뛰기가 20시간이 지나면 한 번 더 헛걸음한다.
12-27 07:18 · 09:49 두 번 '받아도 봉 0개 703' → 09:49 에 703개를 '그대로'로 적어 20시간 건너뜀 (00:07 · 02:14 · 03:34 건너뛴 날 703).
12-28 06:01 표시가 끝나 다시 받았는데 여전히 0개였지만 '그중 0개는 … 그대로' 였다: 적을 때 0개 기억(_ZERO_SEEN)을 지워서,
이미 두 번 0개로 확인된 날도 처음 본 날처럼 다음 묶음에서 한 번 더 받아야 했다 (20시간마다 703번 · 약 70초 헛걸음).
→ 두 번 0개로 확인된 날은, 표시가 끝난 뒤 다시 받아 또 0개면 바로 '그대로'로 다시 적는다 (얇은 날과 같은 방식)."""
from backtest import toss_dataset as TD
from tests.test_dataset_refetch_1226 import _cli, _setup
from datetime import timedelta


async def test_confirmed_zero_day_is_remarked_right_after_expiry(tmp_path, monkeypatch):
    TD._THIN_LOGGED.clear()
    TD._ZERO_SEEN.clear()
    getattr(TD, "_ZERO_OK", set()).clear()
    s, days, syms, clock = _setup(tmp_path, monkeypatch, n_syms=60)
    dlog, mlog = [], []
    empty = set(syms[:5])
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
        ds = await TD.build_from_toss(s, "KR", 4, top_n=60, progress=lambda *_: None, cli=cli())
        ds.close()
        return list(asked)

    assert await build()
    assert await build()
    assert await build() == []                                  # 두 번 0개 → 건너뜀
    clock["now"] = clock["now"] + timedelta(seconds=TD.THIN_RETRY_S + 600)
    assert await build(), "표시가 끝나면 한 번은 다시 받아 본다"
    again = await build()
    assert again == [], f"다시 받아도 0개였으면 바로 다시 건너뛰어야 한다 (받은 것: {sorted(set(again))})"
    TD._THIN_LOGGED.clear()
    TD._ZERO_SEEN.clear()
    getattr(TD, "_ZERO_OK", set()).clear()
    TD._DAILY.clear()
