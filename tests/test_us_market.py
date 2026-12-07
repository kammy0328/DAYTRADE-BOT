"""미국장 지원: 호가단위, 현지 시각 장 단계(서머타임), 가격 문자열, 시장별 WS 라우팅."""
from datetime import datetime
from zoneinfo import ZoneInfo

from broker.toss_client import TossClient
from config.settings import load_settings
from core.clock import KST, MarketSchedule, Phase
from core.market import market_of, sec_of
from core.ticks import add_ticks, fmt_price, round_to_tick, tick_size

ET = ZoneInfo("America/New_York")


def test_us_tick_rules():
    assert tick_size(12.34, "US_STOCK") == 0.01
    assert tick_size(0.5, "US_STOCK") == 0.0001
    assert round_to_tick(12.345, "down", "US_STOCK") == 12.34
    assert round_to_tick(12.341, "up", "US_STOCK") == 12.35
    assert add_ticks(12.34, 1, "US_STOCK") == 12.35
    assert add_ticks(12.34, -2, "US_STOCK") == 12.32
    assert fmt_price(12.3, "US_STOCK") == "12.30"
    assert fmt_price(0.12345, "US_STOCK") == "0.1235" or fmt_price(0.12345, "US_STOCK") == "0.1234"
    assert fmt_price(10010.0, "STOCK") == "10010"


def test_symbol_market_detection():
    assert market_of("005930") == "KR" and market_of("0101N0") == "KR"
    assert market_of("AAPL") == "US" and market_of("BRK.B") == "US"
    assert sec_of("AAPL") == "US_STOCK" and sec_of("005930") == "STOCK"


def test_us_settings_defaults(tmp_path, monkeypatch):
    monkeypatch.setenv("US_RISK_CAPITAL", "5000")
    s = load_settings("paper", env_file=tmp_path / "none.env", market="US")
    assert s.market == "US" and s.risk.capital == 5000
    assert s.risk.commission_rate == 0.001
    assert s.schedule.market_open == "09:30" and s.regime.indices == ["SPY", "QQQ"]
    kr = load_settings("paper", env_file=tmp_path / "none.env", market="KR")
    assert kr.risk.capital != 5000 and kr.schedule.market_open == "09:00"


def test_us_phases_in_local_time_with_dst(tmp_path):
    s = load_settings("paper", env_file=tmp_path / "none.env", market="US")
    sch = MarketSchedule(s)
    # 겨울(EST): 09:40 ET = 23:40 KST
    assert sch.phase(datetime(2026, 12, 7, 23, 40, tzinfo=KST)) == Phase.TRADING
    assert sch.phase(datetime(2026, 12, 7, 9, 32, tzinfo=ET)) == Phase.OPENING
    assert sch.phase(datetime(2026, 12, 7, 15, 50, tzinfo=ET)) == Phase.LIQUIDATION
    # 여름(EDT): 09:40 ET = 22:40 KST
    assert sch.phase(datetime(2026, 7, 7, 22, 40, tzinfo=KST)) == Phase.TRADING
    # 토스 캘린더(KST 표기) 반영: 조기 폐장 13:00 ET
    sch.apply_calendar({"startTime": "2026-11-27T23:30:00+09:00", "endTime": "2026-11-28T03:00:00+09:00"})
    assert sch.close_t.hour == 13


def test_shared_client_routes_ticks_by_market(settings):
    c = TossClient(settings)
    got = {"KR": [], "US": []}
    c.register("KR", on_tick=got["KR"].append)
    c.register("US", on_tick=got["US"].append)
    c.handle_frame({"type": "message", "topic": "trade:kr:005930",
                    "data": {"price": "71000", "volume": "1", "timestamp": "2026-12-07T10:00:00+09:00"}})
    c.handle_frame({"type": "message", "topic": "trade:us:AAPL",
                    "data": {"price": "231.5", "volume": "10", "timestamp": "2026-12-07T23:40:00+09:00"}})
    assert got["KR"][0].symbol == "005930"
    t = got["US"][0]
    assert t.symbol == "AAPL" and t.price == 231.5 and t.ts.tzinfo == ET and t.ts.hour == 9
    c._desired["KR"] = ["005930"]
    c._desired["US"] = ["AAPL"]
    c.account_seq = "3"
    decl = c._declaration()
    assert {"type": "trade:kr", "codes": ["005930"]} in decl and {"type": "trade:us", "codes": ["AAPL"]} in decl
