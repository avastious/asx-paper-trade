"""Smoke tests that the environment is usable. Phase 0 logic tests go in their own files."""
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

SYD = ZoneInfo("Australia/Sydney")
NY = ZoneInfo("America/New_York")


def test_tz_database_available():
    # 16:10 Sydney on a summer (AEDT, UTC+11) day.
    close = datetime(2026, 1, 15, 16, 10, tzinfo=SYD)
    assert close.astimezone(timezone.utc) == datetime(2026, 1, 15, 5, 10, tzinfo=timezone.utc)
    # Winter (AEST, UTC+10).
    close = datetime(2026, 7, 15, 16, 10, tzinfo=SYD)
    assert close.astimezone(timezone.utc) == datetime(2026, 7, 15, 6, 10, tzinfo=timezone.utc)


def test_new_york_zone_available():
    offset = datetime(2026, 7, 1, 9, 30, tzinfo=NY).utcoffset()
    assert offset is not None and offset.total_seconds() == -4 * 3600


def test_core_imports():
    import matplotlib  # noqa: F401
    import numpy  # noqa: F401
    import pandas  # noqa: F401
    import sklearn  # noqa: F401
    import yfinance  # noqa: F401
