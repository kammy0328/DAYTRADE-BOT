import sys
from datetime import datetime
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from config.settings import Settings  # noqa: E402
from core.clock import KST, SimClock  # noqa: E402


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
