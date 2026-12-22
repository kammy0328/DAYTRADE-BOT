import sys
from datetime import datetime
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from config.settings import Settings  # noqa: E402
from core.clock import KST, SimClock  # noqa: E402
from core import live_lock  # noqa: E402


@pytest.fixture(autouse=True)
def _unlocked():
    """앱의 기본은 '실거래 잠금 켜짐'이다. 실거래 동작을 보는 기존 테스트는 푼 상태에서 돌리고, 잠금은 test_live_lock.py 가 따로 켜서 본다.
    PC 의 진짜 잠금 파일은 읽지도 쓰지도 않는다."""
    lk = live_lock.LiveLock(None)
    lk.on = False
    live_lock.set_instance(lk)
    yield lk
    live_lock.set_instance(None)


@pytest.fixture
def settings(tmp_path):
    s = Settings()
    s.mode = "paper"
    s.db_path = str(tmp_path / "t.sqlite3")
    s.risk.capital = 10_000_000
    s.risk.commission_rate = 0.00015
    s.risk.sell_tax_rate = 0.002
    return s


@pytest.fixture
def clock():
    return SimClock(datetime(2026, 12, 7, 10, 0, 0, tzinfo=KST), manual=True)
