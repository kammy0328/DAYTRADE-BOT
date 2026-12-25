"""12-26 PC(1.1.186) 기록: 국내 묶음이 두 번 연달아 '모자란 날 703개를 받음 (그중 0개는 다시 받아도 그대로)' 였다.
미국은 같은 줄에서 2,780개 중 2,625개가 적혔다. 국내 날들이 왜 '그대로'로 적히지 않는지(받아도 봉 0개인지, 봉이 늘었는지,
오류인지, 마감 30분 전인지) 기록만으로는 알 수 없었다 → 같은 줄에 까닭별 수를 남긴다 (동작은 그대로, 기록만)."""
import logging

from backtest import toss_dataset as TD
from tests.test_dataset_refetch_1226 import _cli, _setup


async def test_log_line_says_why_days_were_not_marked(tmp_path, monkeypatch, caplog):
    TD._THIN_LOGGED.clear()
    s, days, syms, clock = _setup(tmp_path, monkeypatch, n_syms=60)
    dlog, mlog = [], []
    empty = set(syms[:5])                     # 토스가 분봉을 하나도 주지 않는 종목 (예: 거래 정지·오래된 날)

    def cli():
        c = _cli(days, syms, dlog, mlog)
        orig = c.get_candles_1m

        async def fake(sym, n, before=None):
            if sym in empty:
                await orig(sym, n, before)    # 호출 기록만 남긴다
                return []
            return await orig(TD_THIN, n, before)          # 나머지는 전 종목이 얇은 날 (봉 120개)
        c.get_candles_1m = fake
        return c

    async def build():
        caplog.clear()
        with caplog.at_level(logging.INFO, logger="dataset"):
            ds = await TD.build_from_toss(s, "KR", 4, top_n=60, progress=lambda *_: None, cli=cli())
        ds.close()
        return [r.getMessage() for r in caplog.records if "분봉: 모자란 날" in r.getMessage()]

    first = await build()
    assert len(first) == 1
    n_empty = 5 * 4
    assert f"받아도 봉 0개 {n_empty}" in first[0]                       # 빈 종목 5개 × 4일
    second = await build()
    # 두 번째: 얇은 날은 그대로라 적히고, 봉 0개인 날은 여전히 적히지 않는다 → 까닭이 줄에 보인다
    assert len(second) == 1 and f"받아도 봉 0개 {n_empty}" in second[0] and "처음 받았거나 봉 늘어남 0" in second[0]
    assert "받다 오류 0" in second[0] and "마감 30분 전 0" in second[0]
    TD._THIN_LOGGED.clear()
    TD._DAILY.clear()


TD_THIN = "000030"
