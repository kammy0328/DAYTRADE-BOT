"""연구 일지, 다음 개장 시각, 모드 전환용 .env 수정."""
import json
from datetime import datetime
from zoneinfo import ZoneInfo

from core.models import ExitReason
from storage.journal import Journal
from tests.test_order_manager import Rig, drain

KST = ZoneInfo("Asia/Seoul")


def test_journal_lines_and_daily_files(tmp_path):
    j = Journal(tmp_path, "US", "paper", ZoneInfo("America/New_York"))
    j.write(datetime(2026, 12, 7, 23, 40, tzinfo=KST), "signal", s="NVDA", f={"rvol": 2.512345678})
    j.write(datetime(2026, 12, 8, 14, 10, tzinfo=KST), "phase", frm="AFTER", to="CLOSED")   # 뉴욕은 다음 날
    j.close()
    files = sorted(p.name for p in tmp_path.iterdir())
    assert files == ["us_paper_2026-12-07.jsonl", "us_paper_2026-12-08.jsonl"]
    row = json.loads((tmp_path / files[0]).read_text(encoding="utf-8").splitlines()[0])
    assert row["k"] == "signal" and row["f"]["rvol"] == 2.512346


def test_disabled_journal_writes_nothing(tmp_path):
    j = Journal(tmp_path, "KR", "paper", KST, enabled=False)
    j.write(datetime(2026, 12, 7, 10, tzinfo=KST), "bar")
    assert not any(tmp_path.iterdir())


async def test_trade_record_has_mfe_mae_and_entry_features(settings, clock):
    r = Rig(settings, clock)
    got = []

    class J:
        def write(self, now, kind, **d):
            got.append((kind, d))
    r.om.journal = J()
    await r.open("005930", 10, 10_000)
    pos = r.pf.positions["005930"]
    pos.entry_meta = {"rvol": 3.0}
    for px in (10_300, 9_900, 10_100):
        r.pf.mark("005930", px)
        r.pf.positions["005930"].peak_price = max(pos.peak_price, px)
    await r.om.submit_exit("005930", 10, ExitReason.TAKE_PROFIT)
    await drain()
    r.tick("005930", 10_100, 10_000)
    await drain()
    kinds = [k for k, _ in got]
    assert "entry" in kinds and "exit" in kinds and "fill" in kinds and "trade" in kinds
    t = next(d for k, d in got if k == "trade")
    assert t["mfe_pct"] > 0.02 and t["mae_pct"] < 0 and t["entry_meta"] == {"rvol": 3.0}


def test_next_open(settings):
    from core.clock import MarketSchedule
    kr = MarketSchedule(settings)
    mon_night = datetime(2026, 12, 7, 22, 28, tzinfo=KST)
    assert kr.next_open(mon_night) == datetime(2026, 12, 8, 9, 0, tzinfo=KST)
    fri_night = datetime(2026, 12, 11, 22, 0, tzinfo=KST)
    assert kr.next_open(fri_night).date().isoformat() == "2026-12-14"


def test_set_env_value(tmp_path):
    from main import set_env_value
    p = tmp_path / ".env"
    p.write_text("# 모드\nBOT_MODE=paper\nRISK_CAPITAL=1000\n", encoding="utf-8")
    set_env_value(p, "BOT_MODE", "live")
    assert p.read_text(encoding="utf-8") == "# 모드\nBOT_MODE=live\nRISK_CAPITAL=1000\n"
    set_env_value(p, "UI_PORT", "9000")
    assert p.read_text(encoding="utf-8").endswith("UI_PORT=9000\n")


def test_calendar_sanity_and_naive_kst(settings):
    from core.clock import MarketSchedule
    from config.settings import load_settings
    us = MarketSchedule(load_settings("paper", market="US"))
    us.apply_calendar({"startTime": "2026-12-07T23:30:00", "endTime": "2026-12-08T06:00:00"})   # 시간대 없는 KST 표기
    assert us.open_t.strftime("%H:%M") == "09:30"
    us.apply_calendar({"startTime": "2026-12-07T09:30:00+09:00", "endTime": "2026-12-07T16:00:00+09:00"})  # 엉뚱한 값
    assert us.open_t.strftime("%H:%M") == "09:30" and us.calendar_note
    now = datetime(2026, 12, 7, 22, 50, tzinfo=KST)
    assert (us.next_open(now) - now).total_seconds() == 40 * 60


def test_engine_journal_paths_run_with_journal_enabled(settings, tmp_path):
    """연구 일지가 켜진 상태(페이퍼·실거래)에서 1분봉 마감·특징값·1분 스냅샷이 예외 없이 돈다."""
    from datetime import timedelta
    from core.models import Candle
    from engine import Engine
    from storage.journal import Journal
    settings.mode = "demo"
    e = Engine(settings)
    e.journal = Journal(tmp_path / "j", "KR", "paper", KST, enabled=True)
    now = e.clock.now()
    ser = e.candles.get("005930")
    ser.cum_vol, ser.cum_amt, ser.last_price = 1000.0, 100500.0, 100.5
    bar = Candle("005930", now - timedelta(minutes=1), 1, 100, 101, 99, 100.5, 1000, 100500, True)
    ser.bars1.append(bar)
    e.scanner.held = {"005930"}
    e.pf.positions = {"005930": object()}
    e._on_bar_close("005930", bar)
    e.pf.positions = {}
    f = e._features("005930")
    assert f["vwap"] and f["last"] == 100.5
    e.phase = type(e.phase).TRADING
    e._journal_minute()
    e.journal.close()
    lines = [json.loads(x) for p in (tmp_path / "j").iterdir() for x in p.read_text(encoding="utf-8").splitlines()]
    kinds = {x["k"] for x in lines}
    assert {"bar", "watch", "regime"} <= kinds
    e.db.close()


async def test_chart_payload_has_fills_and_trades(settings, clock):
    """차트에 매수·매도 표시를 그릴 체결 기록과 거래가 들어간다."""
    from core.models import ExitReason
    from engine import Engine
    settings.mode = "demo"
    e = Engine(settings)
    r = Rig(settings, clock)
    r.om.db = e.db
    r.pf.db = getattr(r.pf, "db", None)
    await r.open("005930", 10, 10_000)
    await r.om.submit_exit("005930", 10, ExitReason.TAKE_PROFIT)
    await drain()
    r.tick("005930", 10_100, 10_000)
    await drain()
    e.day = clock.now().astimezone(e.tz).date()
    p = e.chart("005930")
    sides = [f["side"] for f in p["fills"]]
    assert "BUY" in sides and "SELL" in sides and all(isinstance(f["ts"], int) for f in p["fills"])
    assert len(p["trades"]) == 1
    e.db.close()


def test_day_report_html(tmp_path):
    from storage.day_report import build_day_report
    jp = tmp_path / "us_paper_2026-12-07.jsonl"
    jp.write_text("\n".join(json.dumps(x) for x in [
        {"k": "signal", "s": "NVDA", "block": "시장 필터: QQQ -1.6% 급락"},
        {"k": "signal", "s": "NVDA", "block": ""},
        {"k": "entry", "s": "NVDA"},
        {"k": "regime", "locked": True}, {"k": "regime", "locked": False},
        {"k": "trade", "s": "NVDA", "exit_t": "2026-12-07T10:05:00-05:00", "hold_s": 300, "mfe_pct": 0.012,
         "mae_pct": -0.004, "r_mult": 1.4}]), encoding="utf-8")
    trades = [{"symbol": "NVDA", "name": "엔비디아", "entry_time": "2026-12-07T10:00:00-05:00",
               "exit_time": "2026-12-07T10:05:00-05:00", "qty": 2, "entry_price": 180.0, "exit_price": 182.0,
               "net": 3.5, "costs": 0.5, "reason": "TAKE_PROFIT"}]
    h = build_day_report("US", "paper", "2026-12-07", trades, 1000, jp, {"net": 3.5, "days": 1}, "모멘텀 돌파")
    assert "엔비디아" in h and "익절" in h and "+1.20%" in h and "시장 필터" in h and "1분" in h
