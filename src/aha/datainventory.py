"""The inventory of personal data the database may hold, and how to delete it.

Privacy rule (#99): **every table must declare who its rows belong to and how long they are kept**,
so a user's or a server's data can always be found and deleted. This module is that declaration,
and
``tests/test_datainventory.py`` fails when a migration creates a table that is not listed here (or
when an entry here has no table), so the rule cannot be forgotten.

To add a table: write the migration, then add an entry below naming the column that holds the
Discord user id and/or guild id (``None`` if the table is not per user or per guild), say why the
rows exist (``purpose``, copied from the "Why" column of its row in ``docs/privacy.md``), say in
words how long rows are kept (``retention``) and in a closed vocabulary (``policy``, below). Then
implement the purge for it where the feature lives. The rules behind all this are in
``docs/data-rules.md``.

``policy`` is what a test can check:

* ``rolling:<N>d``: a row is deleted ``N`` days after it was written or last used. ``swept_by``
  must name the mechanism that deletes it: ``"retention_sweep"`` (a store listed in
  :func:`aha.cogs.retention.sweepers`) or ``"scheduler"`` (the job scheduler's own clean-up).
* ``until-<what>``: a row lives until an event, such as ``until-run``, ``until-unfollowed`` or
  ``until-event+7d`` (the event plus a number of days). Some purge path ends it: the feature's own
  chain, ``/forgetme``, or the departed-guild purge.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

__all__ = ["EXEMPT_TABLES", "INVENTORY", "POLICY", "SWEEP_MECHANISMS", "TableData"]

#: The closed vocabulary of :attr:`TableData.policy`.
POLICY = re.compile(r"rolling:[1-9]\d*d|until-[a-z]+(?:-[a-z]+)*(?:\+[1-9]\d*d)?")

#: The values :attr:`TableData.swept_by` may take.
SWEEP_MECHANISMS = frozenset({"retention_sweep", "scheduler"})


@dataclass(frozen=True, slots=True)
class TableData:
    """What a table holds, whose it is, and for how long."""

    #: Column holding the Discord user id the row belongs to, or ``None``.
    user_column: str | None
    #: Column holding the Discord guild id the row belongs to, or ``None``.
    guild_column: str | None
    #: Plain-language retention, mirrored in docs/privacy.md.
    retention: str
    #: Why the rows exist: the "Why" text of the table's row in docs/privacy.md (a test checks it).
    purpose: str
    #: Retention in the closed vocabulary of :data:`POLICY`.
    policy: str
    #: For a ``rolling:*`` policy, what deletes expired rows (one of :data:`SWEEP_MECHANISMS`).
    swept_by: str | None = None


#: Tables that hold no personal data: the migration runner's own bookkeeping.
EXEMPT_TABLES = frozenset({"schema_migrations"})

#: Every other table.
INVENTORY: dict[str, TableData] = {
    "guild_settings": TableData(
        user_column="updated_by",
        guild_column="guild_id",
        retention=(
            "until a server admin resets it or the bot has been out of the server for 30 days, "
            "then the row is deleted; updated_by is only the id of the last admin who changed it"
        ),
        purpose="to apply a server's choices (log channel, disabled commands)",
        policy="until-guild-departure+30d",
    ),
    "summarize_usage": TableData(
        user_column="user_id",
        guild_column=None,
        retention=(
            "a daily counter per user (never the text), kept 7 days and then deleted; deleted at "
            "once by /forgetme"
        ),
        purpose="to summarize text you ask about",
        policy="rolling:7d",
        swept_by="retention_sweep",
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
        purpose="to remind you when a show's next episode comes out",
        policy="until-unfollowed",
    ),
    "events": TableData(
        user_column="host_id",
        guild_column="guild_id",
        retention=(
            "until the event is over: a week after it starts the event and everyone's answers are "
            "deleted, a cancelled event is deleted the same way; deleted at once by /forgetme "
            "(the events you host), and a server's events are deleted when the bot has been out "
            "of that server for 30 days; only the title, description, time, the timezone you "
            "typed, channel, who hosts it and the id of the role to ping (server data, never a "
            "person) are kept"
        ),
        purpose="to let people sign up for an event and remind those who did",
        policy="until-event+7d",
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
        purpose="to let people sign up for an event and remind those who did",
        policy="until-event+7d",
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
        purpose="to play the YouTube video you link, and keep the queue across restarts",
        policy="until-played",
    ),
    "scheduled_jobs": TableData(
        user_column="user_id",
        guild_column="guild_id",
        retention=(
            "until the job runs, then the row is deleted; a job that keeps failing is kept "
            "dead for 7 days for debugging, then deleted"
        ),
        purpose="to deliver your reminder later",
        policy="until-run",
    ),
    "mod_cases": TableData(
        user_column="target_id",
        guild_column="guild_id",
        retention=(
            "each server chooses 30 to 730 days (365 unless it chose otherwise) and a case older "
            "than that is deleted by the daily clean-up; a sanction that is still running is kept "
            "until it ends plus that period; /forgetme deletes every case about you at once and "
            "removes your id from cases you handled (they stay for the server); a server's cases "
            "are deleted when the bot has been out of it for 30 days; deleting a case never lifts "
            "a ban or timeout, which Discord keeps"
        ),
        purpose="to give a server's moderators a consistent record of what was done",
        policy="rolling:365d",
        swept_by="retention_sweep",
    ),
    "mod_pending": TableData(
        user_column="actor_id",
        guild_column="guild_id",
        retention=(
            "a kick, ban or softban waits for its confirm button for 2 minutes and is deleted when "
            "the button is used; an unused one is deleted by the daily clean-up; it holds the "
            "moderator's and the member's ids and the typed reason; deleted at once by /forgetme "
            "(either side) and with a server's data"
        ),
        purpose="to confirm a sanction before it is carried out",
        policy="rolling:1d",
        swept_by="retention_sweep",
    ),
    "mod_escalation_rules": TableData(
        user_column=None,
        guild_column="guild_id",
        retention=(
            "the rules a server's admin set (at most five: how many active warnings make Aha "
            "time out, kick or ban, and for how long); no personal data; kept until the admin "
            "clears them, and deleted with the server's data"
        ),
        purpose="to act on warnings the way a server's admin chose",
        policy="until-guild-departure+30d",
    ),
    "mod_case_counters": TableData(
        user_column=None,
        guild_column="guild_id",
        retention="the last case number of a server, deleted with the server's data",
        purpose="to give a server's moderation cases consecutive numbers",
        policy="until-guild-departure+30d",
    ),
    "data_exports": TableData(
        user_column="user_id",
        guild_column=None,
        retention=(
            "when you last used /mydata, so it can be limited to once an hour; deleted a day "
            "later by the daily clean-up, and at once by /forgetme"
        ),
        purpose="to limit how often you can export your data",
        policy="rolling:1d",
        swept_by="retention_sweep",
    ),
}
