"""Tests for market_hours module -- pure datetime logic, no mocks needed."""

from datetime import date, datetime, time

import pytest

from guardian.market_hours import (
    ET,
    HALF_DAY_CLOSE,
    NORMAL_CLOSE,
    compute_flatten_time,
    get_market_close,
    is_market_open,
)


class TestIsMarketOpen:
    def test_regular_weekday(self):
        assert is_market_open(date(2026, 3, 3)) is True  # Tuesday

    def test_saturday(self):
        assert is_market_open(date(2026, 3, 7)) is False

    def test_sunday(self):
        assert is_market_open(date(2026, 3, 8)) is False

    def test_christmas_holiday(self):
        assert is_market_open(date(2026, 12, 25)) is False

    def test_thanksgiving_holiday(self):
        assert is_market_open(date(2026, 11, 26)) is False

    def test_half_day_is_still_open(self):
        # Day after Thanksgiving 2026 is a half day, not a holiday
        assert is_market_open(date(2026, 11, 27)) is True

    def test_mlk_day_holiday(self):
        assert is_market_open(date(2026, 1, 19)) is False

    def test_good_friday_holiday(self):
        assert is_market_open(date(2026, 4, 3)) is False


class TestGetMarketClose:
    def test_normal_day(self):
        assert get_market_close(date(2026, 3, 3)) == time(16, 0)

    def test_half_day_after_thanksgiving(self):
        assert get_market_close(date(2026, 11, 27)) == time(13, 0)

    def test_half_day_christmas_eve(self):
        assert get_market_close(date(2026, 12, 24)) == time(13, 0)

    def test_half_day_before_independence_day(self):
        assert get_market_close(date(2026, 7, 2)) == time(13, 0)


class TestComputeFlattenTime:
    def test_normal_day(self):
        result = compute_flatten_time("15:50", date(2026, 3, 3))
        assert result is not None
        assert result.hour == 15
        assert result.minute == 50
        assert result.tzinfo == ET

    def test_market_closed_returns_none(self):
        assert compute_flatten_time("15:50", date(2026, 12, 25)) is None

    def test_weekend_returns_none(self):
        assert compute_flatten_time("15:50", date(2026, 3, 7)) is None

    def test_half_day_preserves_10_min_offset(self):
        # Normal: 15:50 = 10 min before 16:00
        # Half-day: should be 12:50 = 10 min before 13:00
        result = compute_flatten_time("15:50", date(2026, 11, 27))
        assert result is not None
        assert result.hour == 12
        assert result.minute == 50

    def test_half_day_preserves_20_min_offset(self):
        # 15:40 = 20 min before 16:00 -> 12:40 on half day
        result = compute_flatten_time("15:40", date(2026, 11, 27))
        assert result is not None
        assert result.hour == 12
        assert result.minute == 40

    def test_half_day_preserves_30_min_offset(self):
        # 15:30 = 30 min before 16:00 -> 12:30 on half day
        result = compute_flatten_time("15:30", date(2026, 7, 2))
        assert result is not None
        assert result.hour == 12
        assert result.minute == 30

    def test_returns_aware_datetime(self):
        result = compute_flatten_time("15:50", date(2026, 3, 3))
        assert result is not None
        assert result.tzinfo is not None
        assert result.tzname() in ("EST", "EDT")

    def test_2027_half_day(self):
        # Day after Thanksgiving 2027 is Nov 26
        result = compute_flatten_time("15:50", date(2027, 11, 26))
        assert result is not None
        assert result.hour == 12
        assert result.minute == 50
