"""시간대 파일(tzdata)이 없어도 켜진다: 내장 규칙이 zoneinfo 와 같은 결과."""
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import core.tz as tz


def test_fallback_used_when_zoneinfo_missing(monkeypatch):
    import zoneinfo

    def boom(name):
        raise zoneinfo.ZoneInfoNotFoundError(name)
    monkeypatch.setattr(zoneinfo, "ZoneInfo", boom)
    kr, us = tz.get_tz("Asia/Seoul"), tz.get_tz("America/New_York")
    assert datetime(2026, 12, 8, 0, 0, tzinfo=timezone.utc).astimezone(kr).hour == 9
    assert isinstance(us, tz.USEastern)


def test_us_eastern_matches_zoneinfo_across_dst():
    z, f = ZoneInfo("America/New_York"), tz.USEastern()
    t = datetime(2026, 3, 1, tzinfo=timezone.utc)
    while t < datetime(2026, 11, 15, tzinfo=timezone.utc):
        a, b = t.astimezone(z), t.astimezone(f)
        assert (a.replace(tzinfo=None), a.utcoffset()) == (b.replace(tzinfo=None), b.utcoffset())
        t += timedelta(minutes=30)
