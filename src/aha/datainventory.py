"""The inventory of personal data the database may hold, and how to delete it.

Privacy rule (#99): **every table must declare who its rows belong to and how long they are kept**,
so a user's or a server's data can always be found and deleted. This module is that declaration,
and
``tests/test_datainventory.py`` fails when a migration creates a table that is not listed here (or
when an entry here has no table), so the rule cannot be forgotten.

To add a table: write the migration, then add an entry below naming the column that holds the
Discord user id and/or guild id (``None`` if the table is not per user or per guild), and say in
words how long rows are kept. Then implement the purge for it where the feature lives.
"""

from __future__ import annotations

from dataclasses import dataclass

__all__ = ["EXEMPT_TABLES", "INVENTORY", "TableData"]


@dataclass(frozen=True, slots=True)
class TableData:
    """What a table holds, whose it is, and for how long."""

    #: Column holding the Discord user id the row belongs to, or ``None``.
    user_column: str | None
    #: Column holding the Discord guild id the row belongs to, or ``None``.
    guild_column: str | None
    #: Plain-language retention, mirrored in docs/privacy.md.
    retention: str


#: Tables that hold no personal data: the migration runner's own bookkeeping.
EXEMPT_TABLES = frozenset({"schema_migrations"})

#: Every other table. Empty until the first stateful feature (#96-#98) adds one.
INVENTORY: dict[str, TableData] = {
    "guild_settings": TableData(
        user_column="updated_by",
        guild_column="guild_id",
        retention=(
            "until a server admin resets it or the bot has been out of the server for 30 days, "
            "then the row is deleted; updated_by is only the id of the last admin who changed it"
        ),
    ),
    "summarize_usage": TableData(
        user_column="user_id",
        guild_column=None,
        retention=(
            "a daily counter per user (never the text), kept 7 days and then deleted; deleted at "
            "once by /forgetme"
        ),
    ),
    "show_subscriptions": TableData(
        user_column="user_id",
        guild_column="guild_id",
        retention=(
            "until you unfollow the show (/unwatch) or the show ends; deleted at once by "
            "/forgetme, and a channel subscription is deleted when the bot has been out of that "
            "server for 30 days; only the show id and name, where to remind you and the lead "
            "time are kept"
        ),
    ),
    "events": TableData(
        user_column="host_id",
        guild_column="guild_id",
        retention=(
            "until the event is over: a week after it starts the event and everyone's answers are "
            "deleted, a cancelled event is deleted the same way; deleted at once by /forgetme "
            "(the events you host), and a server's events are deleted when the bot has been out "
            "of that server for 30 days; only the title, description, time, channel and who "
            "hosts it are kept"
        ),
    ),
    "event_rsvps": TableData(
        user_column="user_id",
        guild_column=None,
        retention=(
            "until the event is deleted (a week after it starts), or until you change your "
            "answer to one that is not stored; deleted at once by /forgetme, and with the event "
            "when a server's data is deleted; only your answer, your guest count and your note "
            "are kept"
        ),
    ),
    "voice_queue": TableData(
        user_column="requester_id",
        guild_column="guild_id",
        retention=(
            "until the track has played, been removed or skipped, or the queue is stopped; deleted "
            "at once by /forgetme (your queued tracks), and a server's queue is deleted when the "
            "bot has been out of that server for 30 days; only the video id, title, length and "
            "who asked are kept"
        ),
    ),
    "scheduled_jobs": TableData(
        user_column="user_id",
        guild_column="guild_id",
        retention=(
            "until the job runs, then the row is deleted; a job that keeps failing is kept "
            "dead for 7 days for debugging, then deleted"
        ),
    ),
}
