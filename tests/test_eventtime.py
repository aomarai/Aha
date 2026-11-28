"""Tests for reading the date and time typed when creating an event."""

from __future__ import annotations

import zoneinfo
from datetime import UTC, datetime, timedelta

import pytest

from aha.eventtime import MAX_AHEAD, MIN_AHEAD, WhenError, parse_when, resolve_zone

NOW = datetime(2026, 11, 28, 12, 0, tzinfo=UTC)
UTC_ZONE = zoneinfo.ZoneInfo("UTC")
BERLIN = zoneinfo.ZoneInfo("Europe/Berlin")


def test_an_absolute_time_is_read_in_the_given_zone_and_returned_in_utc() -> None:
    assert parse_when("2026-12-05 19:30", UTC_ZONE, NOW) == datetime(
        2026, 12, 5, 19, 30, tzinfo=UTC
    )
    assert parse_when("2026-12-05 19:30", BERLIN, NOW) == datetime(2026, 12, 5, 18, 30, tzinfo=UTC)
    # Summer time: two hours ahead of UTC.
    assert parse_when("2027-06-01 08:00", BERLIN, NOW) == datetime(2027, 6, 1, 6, 0, tzinfo=UTC)


@pytest.mark.parametrize("text", ["2026-12-05T19:30", " 2026-12-5  7:05 ", "2026-12-05 19:30"])
def test_the_usual_spellings_of_an_absolute_time_are_accepted(text: str) -> None:
    assert parse_when(text, UTC_ZONE, NOW).year == 2026


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("3d", timedelta(days=3)),
        ("in 2h 30m", timedelta(hours=2, minutes=30)),
        ("IN 1 week", timedelta(weeks=1)),
    ],
)
def test_a_length_of_time_counts_from_now(text: str, expected: timedelta) -> None:
    assert parse_when(text, BERLIN, NOW) == NOW + expected


@pytest.mark.parametrize(
    "text", ["", "tomorrow", "2026-02-30 10:00", "2026-13-01 10:00", "2026-12-05 25:00", "5x"]
)
def test_text_that_is_not_a_time_is_refused(text: str) -> None:
    with pytest.raises(WhenError) as error:
        parse_when(text, UTC_ZONE, NOW)
    assert error.value.key == "events.when_invalid"


def test_a_start_that_is_too_soon_or_past_is_refused() -> None:
    for text in ("2026-11-28 11:00", "2026-11-28 12:00", "30s"):
        with pytest.raises(WhenError) as error:
            parse_when(text, UTC_ZONE, NOW)
        assert error.value.key == "events.when_past"
    assert parse_when("2026-11-28 12:01", UTC_ZONE, NOW) == NOW + MIN_AHEAD


def test_a_start_more_than_a_year_away_is_refused() -> None:
    far = (NOW + MAX_AHEAD + timedelta(days=1)).strftime("%Y-%m-%d %H:%M")
    for text in (far, "400d", "9999999w"):
        with pytest.raises(WhenError) as error:
            parse_when(text, UTC_ZONE, NOW)
        assert error.value.key == "events.when_far"
    assert parse_when("365d", UTC_ZONE, NOW) == NOW + MAX_AHEAD


def test_a_zone_name_is_matched_ignoring_case_and_empty_means_utc() -> None:
    assert resolve_zone("europe/berlin").key == "Europe/Berlin"
    assert resolve_zone("  UTC ").key == "UTC"
    assert resolve_zone("").key == "UTC"
    assert resolve_zone("   ").key == "UTC"


@pytest.mark.parametrize("name", ["Mars/Olympus", "Berlin time", "../etc/passwd"])
def test_an_unknown_zone_is_refused(name: str) -> None:
    with pytest.raises(WhenError) as error:
        resolve_zone(name)
    assert error.value.key == "events.tz_invalid"


def test_a_time_beyond_the_calendar_is_too_far_not_a_crash() -> None:
    for text, zone in (
        ("0001-01-01 00:00", zoneinfo.ZoneInfo("Asia/Tokyo")),  # earlier than UTC can show
        ("9999-12-31 23:59", zoneinfo.ZoneInfo("America/Los_Angeles")),  # later than it can show
    ):
        with pytest.raises(WhenError) as error:
            parse_when(text, zone, NOW)
        assert error.value.key in {"events.when_far", "events.when_past"}


def test_a_time_the_clocks_skip_is_refused_and_a_repeated_one_takes_the_first() -> None:
    skipped = "2027-03-28 02:30"  # Berlin jumps from 02:00 to 03:00
    with pytest.raises(WhenError) as error:
        parse_when(skipped, BERLIN, NOW)
    assert error.value.key == "events.when_gap"
    # 02:30 on 2027-10-31 happens twice; the first one (summer time, UTC+2) is used.
    assert parse_when("2027-10-31 02:30", BERLIN, NOW) == datetime(2027, 10, 31, 0, 30, tzinfo=UTC)
    assert parse_when("2027-03-28 03:30", BERLIN, NOW) == datetime(2027, 3, 28, 1, 30, tzinfo=UTC)
