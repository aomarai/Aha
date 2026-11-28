"""Reading the date and time a person types when they create an event.

Two forms are understood: an absolute ``2026-12-05 19:30`` (24-hour clock, read in the timezone the
person gives, UTC by default) and a duration from now such as ``3d`` or ``in 2h 30m`` (the same
syntax as ``/remind``). Anything else, a time already past, or one more than a year away is
refused with a catalogue key the caller shows in the person's language.
"""

from __future__ import annotations

import re
import zoneinfo
from datetime import UTC, datetime, timedelta
from functools import lru_cache

from aha.durations import DurationError, parse_duration

__all__ = ["MAX_AHEAD", "MIN_AHEAD", "WhenError", "parse_when", "resolve_zone"]

#: The soonest an event may start, and the furthest ahead.
MIN_AHEAD = timedelta(minutes=1)
MAX_AHEAD = timedelta(days=365)

_ABSOLUTE = re.compile(r"(\d{4})-(\d{1,2})-(\d{1,2})[ t]+(\d{1,2}):(\d{2})")


class WhenError(ValueError):
    """A date, time or timezone the person typed cannot be used."""

    def __init__(self, key: str) -> None:
        super().__init__(key)
        #: The message catalogue key that explains it.
        self.key = key


@lru_cache(maxsize=1)
def _zones() -> dict[str, str]:
    """Lower-cased IANA zone name to its canonical spelling."""
    return {name.lower(): name for name in zoneinfo.available_timezones()}


def resolve_zone(name: str) -> zoneinfo.ZoneInfo:
    """The timezone called ``name`` (any capitalisation; empty means UTC)."""
    cleaned = name.strip()
    if not cleaned:
        return zoneinfo.ZoneInfo("UTC")
    canonical = _zones().get(cleaned.lower())
    if canonical is None:
        raise WhenError("events.tz_invalid")
    return zoneinfo.ZoneInfo(canonical)


def parse_when(text: str, zone: zoneinfo.ZoneInfo, now: datetime) -> datetime:
    """The start time ``text`` names, in UTC.

    ``now`` must be timezone-aware. Raises :class:`WhenError` for text that is neither form, a
    date that does not exist, a start less than :data:`MIN_AHEAD` away or beyond
    :data:`MAX_AHEAD`.
    """
    cleaned = text.strip().lower()
    match = _ABSOLUTE.fullmatch(cleaned)
    if match:
        year, month, day, hour, minute = (int(part) for part in match.groups())
        try:
            local = datetime(year, month, day, hour, minute, tzinfo=zone)
            start = local.astimezone(UTC)
        except ValueError:
            raise WhenError("events.when_invalid") from None
        except OverflowError:  # year 1 or 9999 in a zone that pushes it out of range
            raise WhenError("events.when_far") from None
        if start.astimezone(zone).replace(tzinfo=None) != local.replace(tzinfo=None):
            raise WhenError("events.when_gap")  # clocks skip this time (spring forward)
    else:
        try:
            start = now + parse_duration(cleaned.removeprefix("in ").strip())
        except DurationError:
            raise WhenError("events.when_invalid") from None
        except OverflowError:  # a length so large that the date does not exist
            raise WhenError("events.when_far") from None
    if start < now + MIN_AHEAD:
        raise WhenError("events.when_past")
    if start > now + MAX_AHEAD:
        raise WhenError("events.when_far")
    return start
