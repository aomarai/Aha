"""Tests for an event's scheduled steps: remind, start and purge."""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from typing import Any, cast

import discord
import pytest

from aha.cogs import events as events_module
from aha.cogs.events import PURGE_AFTER, Events, _mention_chunks
from aha.eventstore import Rsvp
from aha.i18n import t
from aha.jobstore import Job
from aha.scheduler import UnknownStageError
from tests.helpers import Named, http_error
from tests.test_events import (
    NOW,
    START,
    FakeStore,
    RoleChannel,
    make,
    make_event,
    make_guild,
    make_role,
    replace_event,
    run,
    use,
)


class Channel(discord.abc.Messageable):
    """A channel that records what is sent and the card message it can edit."""

    def __init__(self, fail: Exception | None = None) -> None:
        self.fail = fail
        self.sent: list[tuple[str, dict[str, Any]]] = []
        self.edits: list[dict[str, Any]] = []
        self.fetched: list[int] = []

    async def _get_channel(self) -> Any:  # pragma: no cover - not used
        return self

    async def send(self, content: str | None = None, **kwargs: Any) -> Any:
        if self.fail is not None:
            raise self.fail
        self.sent.append((cast("str", content), kwargs))
        return Named(id=1)

    async def fetch_message(self, message_id: int) -> Any:
        self.fetched.append(message_id)

        async def edit(**kwargs: Any) -> None:
            self.edits.append(kwargs)

        return Named(id=message_id, edit=edit)


def job(stage: str, *, job_id: int = 5, event_id: int = 1, **payload: Any) -> Job:
    return Job(
        id=job_id,
        kind="event",
        run_at=NOW,
        user_id=None,
        guild_id=11,
        payload={"event_id": event_id, "stage": stage, **payload},
        attempts=0,
    )


def setup(
    *, answers: dict[int, str] | None = None, event: Any = None, channel: Any = None
) -> tuple[Events, FakeStore, Any]:
    store = FakeStore()
    store.events[1] = event or make_event(id=1, job_id=5, message_id=9)
    for user_id, response in (answers or {}).items():
        store.rsvps[(1, user_id)] = Rsvp(user_id, response, 0, "")
    cog = make(store)
    channel = channel or Channel()
    cast("Any", cog.bot).channels[22] = channel
    return cog, store, channel


def deliver(cog: Events, work: Job) -> None:
    run(cog.deliver(work))


# ----------------------------------------------------------------------------- remind


def test_the_reminder_pings_those_going_and_maybe_and_moves_on_to_the_start(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cog, store, channel = setup(answers={10: "going", 11: "maybe", 12: "no", 13: "going"})
    use(cog, monkeypatch)

    deliver(cog, job("remind"))

    ((content, kwargs),) = channel.sent
    unix = int(START.timestamp())
    assert content == (
        f"**Game night** starts <t:{unix}:R>.\nhttps://discord.com/channels/11/22/9\n"
        "<@10> <@13> <@11>"
    )
    assert [user.id for user in kwargs["allowed_mentions"].users] == [10, 13, 11]
    assert (
        kwargs["allowed_mentions"].everyone is False and kwargs["allowed_mentions"].roles is False
    )
    assert kwargs["nonce"] == "ev5.0"
    assert store.advances == [(1, 5, START, {"stage": "start"}, None)]


def test_the_reminder_is_written_in_the_events_language(monkeypatch: pytest.MonkeyPatch) -> None:
    event = make_event(id=1, job_id=5, message_id=None, locale="de", title="*Spiele*")
    cog, _, channel = setup(answers={10: "going"}, event=event)
    use(cog, monkeypatch)

    deliver(cog, job("remind"))

    ((content, _),) = channel.sent
    unix = int(START.timestamp())
    assert content == f"**\\*Spiele\\*** beginnt <t:{unix}:R>.\n<@10>"  # no link without a message


def test_without_answers_nothing_is_sent_but_the_chain_goes_on(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cog, store, channel = setup(answers={12: "no"})
    use(cog, monkeypatch)

    deliver(cog, job("remind"))

    assert channel.sent == []
    assert store.advances == [(1, 5, START, {"stage": "start"}, None)]


def test_a_reminder_that_runs_after_the_start_is_not_sent(monkeypatch: pytest.MonkeyPatch) -> None:
    cog, store, channel = setup(answers={10: "going"})
    monkeypatch.setattr(events_module, "utcnow", lambda: START)  # exactly at the start

    deliver(cog, job("remind"))

    assert channel.sent == []
    assert store.advances[0][3] == {"stage": "start"}


def test_a_very_large_event_is_pinged_in_several_messages_and_capped(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    people = {100_000_000_000_000_000 + n: "going" for n in range(900)}
    cog, store, channel = setup(answers=people)
    use(cog, monkeypatch)

    with caplog.at_level(logging.WARNING):
        deliver(cog, job("remind"))

    assert len(channel.sent) == 5
    assert all(len(content) <= 2000 for content, _ in channel.sent)
    assert channel.sent[0][0].startswith("**Game night** starts")
    assert not channel.sent[1][0].startswith("**")
    assert [kwargs["nonce"] for _, kwargs in channel.sent] == [f"ev5.{n}" for n in range(5)]
    pinged = [u.id for _, kwargs in channel.sent for u in kwargs["allowed_mentions"].users]
    assert len(pinged) == len(set(pinged)) and set(pinged) <= set(people)
    assert len(pinged) < 900
    assert "Event 1: 900 people were not pinged" in [r.getMessage() for r in caplog.records]
    assert len(store.advances) == 1


def test_a_channel_that_is_gone_skips_the_reminder_and_keeps_the_chain(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    cog, store, _ = setup(answers={10: "going"})
    use(cog, monkeypatch)
    bot = cast("Any", cog.bot)
    del bot.channels[22]

    async def gone(channel_id: int) -> Any:
        raise discord.NotFound(cast("Any", Named(status=404, reason="gone")), "gone")

    bot.fetch_channel = gone

    with caplog.at_level(logging.INFO):
        deliver(cog, job("remind"))

    assert len(store.advances) == 1
    assert "Event 1: no channel to remind in" in [r.getMessage() for r in caplog.records]


def test_a_channel_that_is_not_for_messages_skips_the_reminder(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cog, store, _ = setup(answers={10: "going"})
    use(cog, monkeypatch)
    cast("Any", cog.bot).channels[22] = Named()  # a category

    deliver(cog, job("remind"))

    assert len(store.advances) == 1


def test_a_channel_that_refuses_the_reminder_is_logged_and_the_chain_goes_on(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    forbidden = discord.Forbidden(cast("Any", Named(status=403, reason="no")), "no")
    cog, store, _ = setup(answers={10: "going"}, channel=Channel(fail=forbidden))
    use(cog, monkeypatch)

    with caplog.at_level(logging.INFO):
        deliver(cog, job("remind"))

    assert len(store.advances) == 1
    assert "Event 1: the channel does not take the reminder" in [
        r.getMessage() for r in caplog.records
    ]


def test_a_discord_outage_lets_the_scheduler_retry_without_advancing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cog, store, _ = setup(answers={10: "going"}, channel=Channel(fail=http_error()))
    use(cog, monkeypatch)

    with pytest.raises(discord.HTTPException):
        deliver(cog, job("remind"))

    assert store.advances == []


def test_the_channel_is_fetched_when_it_is_not_cached(monkeypatch: pytest.MonkeyPatch) -> None:
    cog, _, channel = setup(answers={10: "going"})
    use(cog, monkeypatch)
    bot = cast("Any", cog.bot)
    bot.get_channel = lambda channel_id: None
    bot.channels[22] = channel

    deliver(cog, job("remind"))

    assert len(channel.sent) == 1


# ----------------------------------------------------------------------------- start


def test_the_start_closes_the_card_and_schedules_the_purge() -> None:
    cog, store, channel = setup(answers={10: "going"})

    deliver(cog, job("start"))

    (edit,) = channel.edits
    assert channel.fetched == [9]
    assert edit["view"] is None
    assert (edit["embed"].description or "").startswith("**This event has started.**")
    assert store.advances == [(1, 5, START + PURGE_AFTER, {"stage": "purge"}, "started")]
    assert store.events[1].status == "started"


def test_a_start_that_is_delivered_twice_changes_nothing_the_second_time() -> None:
    cog, store, channel = setup()

    deliver(cog, job("start"))
    deliver(cog, job("start"))  # the event now points at another job

    assert len(store.advances) == 1 and len(channel.edits) == 1


# ----------------------------------------------------------------------------- purge


def test_the_purge_deletes_the_event() -> None:
    cog, store, _ = setup()

    deliver(cog, job("purge"))

    assert store.drops == [(1, 5)]
    assert 1 not in store.events


def test_a_cancelled_event_is_purged_too() -> None:
    cancelled = replace_event(make_event(id=1, job_id=5), status="cancelled")
    cog, store, _ = setup(event=cancelled)

    deliver(cog, job("purge"))

    assert store.drops == [(1, 5)]


# ----------------------------------------------------------------------------- stale jobs


@pytest.mark.parametrize(
    "work",
    [
        job("remind", event_id=404),  # the event is gone
        job("remind", job_id=99),  # the event moved on to another job
        job("start", job_id=99),
        job("purge", job_id=99),
    ],
)
def test_a_stale_job_does_nothing(work: Job) -> None:
    cog, store, channel = setup(answers={10: "going"})

    deliver(cog, work)

    assert channel.sent == [] and channel.edits == []
    assert store.advances == [] and store.drops == []


def test_a_job_without_an_event_id_or_a_store_is_ignored() -> None:
    cog, store, channel = setup()
    odd = Job(5, "event", NOW, None, 11, {"stage": "remind"}, 0)
    deliver(cog, odd)
    assert store.advances == [] and channel.sent == []

    bare = make(None, bot_db=False)
    deliver(bare, job("remind"))  # must not raise


@pytest.mark.parametrize("stage", ["remind", "start"])
def test_a_step_for_an_event_that_is_no_longer_open_does_nothing(stage: str) -> None:
    cog, store, channel = setup(event=replace_event(make_event(id=1, job_id=5), status="cancelled"))

    deliver(cog, job(stage))

    assert store.advances == [] and channel.sent == [] and channel.edits == []


def test_a_user_is_not_shown_an_unknown_answer_from_a_newer_revision() -> None:
    _cog, store, _ = setup(answers={12: "going", 13: "waitlist"})

    listing = run(store.list_for_user(12, 11, 10))

    assert listing == [(store.events[1], Rsvp(12, "going", 0, ""))]


def test_an_unknown_stage_is_raised_even_on_a_closed_event() -> None:
    cog, store, _ = setup(event=replace_event(make_event(id=1, job_id=5), status="cancelled"))

    with pytest.raises(UnknownStageError) as raised:
        deliver(cog, job("wave"))

    # An unknown stage is raised whatever the event's state is: the scheduler retries, the pod
    # that knows the stage picks the job up (docs/scheduler.md). Nothing in the store changes.
    assert str(raised.value) == "event job 5 has an unknown stage 'wave'"
    assert store.advances == [] and store.drops == []


def test_an_unknown_stage_is_raised_so_the_scheduler_retries_the_job() -> None:
    cog, store, _ = setup()

    with pytest.raises(UnknownStageError) as raised:
        deliver(cog, job("wave"))

    # The scheduler records the error and retries: a pod that knows the stage picks the job up
    # (docs/scheduler.md). Nothing in the store is touched in the meantime.
    assert str(raised.value) == "event job 5 has an unknown stage 'wave'"
    assert store.advances == [] and store.drops == []


# ----------------------------------------------------------------------------- cancelling


def test_a_cancelled_event_is_kept_for_a_week_and_then_purged(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tests.helpers import StubContext
    from tests.test_events import command

    store = FakeStore()
    store.events[1] = make_event(id=1)
    cog = make(store)
    use(cog, monkeypatch)
    ctx = StubContext()
    cast("Any", ctx.author).id = 33
    cast("Any", ctx.author).guild_permissions = discord.Permissions.none()

    command(cog, "cancelevent", ctx, "1")

    assert store.purge_at == [NOW + PURGE_AFTER]
    assert timedelta(days=7) == PURGE_AFTER


def test_a_card_that_cannot_be_posted_is_cancelled_with_a_purge_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tests.helpers import as_interaction
    from tests.test_events import EventInteraction

    store = FakeStore()
    cog = make(store)
    use(cog, monkeypatch)
    interaction = EventInteraction(cog)
    interaction.fail_send = True

    run(
        cog.create(
            as_interaction(interaction),
            title="x",
            when="3d",
            zone="UTC",
            description="",
            lead=timedelta(hours=1),
        )
    )

    assert store.purge_at == [NOW + PURGE_AFTER]


def test_the_german_reminder_text_exists() -> None:
    assert t("events.reminder", "de", title="T", when="W", card="") == "**T** beginnt W."
    assert t("events.reminder", "en-US", title="T", when="W", card="") == "**T** starts W."
    assert datetime(2026, 1, 1, tzinfo=UTC) < NOW


# ----------------------------------------------------------------------------- chunk boundaries


def _ids(*, plain_ids: int, long_ids: int) -> list[int]:
    """People whose mentions count 22 characters (18 digits) or 24 (20 digits) toward a chunk."""
    return [10**17 + n for n in range(plain_ids)] + [10**19 + n for n in range(long_ids)]


def _sent_users(channel: Channel) -> list[list[int]]:
    return [[u.id for u in kwargs["allowed_mentions"].users] for _, kwargs in channel.sent]


def test_a_chunk_holds_exactly_as_many_mentions_as_fit_in_sixteen_hundred_characters(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cog, _, channel = setup(answers=dict.fromkeys(_ids(plain_ids=73, long_ids=0), "going"))
    use(cog, monkeypatch)

    deliver(cog, job("remind"))

    # 72 mentions of 22 characters (21 and a space) are 1584; a 73rd would make 1606
    assert [len(users) for users in _sent_users(channel)] == [72, 1]


def test_a_chunk_that_is_exactly_full_keeps_its_last_mention_and_the_next_starts_empty(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Per chunk: 64 plain (22 each) and 8 long (24 each) mentions are exactly 1600 characters.
    chunk = _ids(plain_ids=64, long_ids=8)
    people = [*chunk, *(i + 5000 for i in chunk), 10**18 + 5]
    cog, _, channel = setup(answers=dict.fromkeys(people, "going"))
    use(cog, monkeypatch)

    deliver(cog, job("remind"))

    assert [len(users) for users in _sent_users(channel)] == [72, 72, 1]


def test_five_messages_are_sent_without_a_warning_and_a_sixth_chunk_is_dropped(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    five = _ids(plain_ids=72 * 5, long_ids=0)
    cog, _, channel = setup(answers=dict.fromkeys(five, "going"))
    use(cog, monkeypatch)
    with caplog.at_level(logging.WARNING):
        deliver(cog, job("remind"))
    assert len(channel.sent) == 5
    assert "people were not pinged" not in caplog.text

    cog, _, channel = setup(answers=dict.fromkeys([*five, 10**18 + 1], "going"))
    use(cog, monkeypatch)
    with caplog.at_level(logging.WARNING):
        deliver(cog, job("remind"))
    assert len(channel.sent) == 5
    assert "people were not pinged" in caplog.text


def test_a_long_title_is_cut_at_eighty_characters_in_the_reminder(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    event = make_event(id=1, job_id=5, message_id=None, title="t" * 90)
    cog, _, channel = setup(answers={10: "going"}, event=event)
    use(cog, monkeypatch)

    deliver(cog, job("remind"))

    assert f"**{'t' * 79}…**" in channel.sent[0][0]


# ----------------------------------------------------------------------------- role pings (#201)


def role_event(ping_role_id: int | None, ping_mode: str) -> Any:
    """An event of the fixtures whose reminder pings ``ping_mode`` (#201)."""
    return replace_event(
        make_event(id=1, job_id=5, message_id=9),
        ping_role_id=ping_role_id,
        ping_mode=ping_mode,
    )


def test_the_reminder_pings_the_role_when_nobody_answered(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    cog, store, channel = setup(event=role_event(700, "role"))
    cast("Any", cog.bot).guilds[11] = make_guild(make_role(700))
    use(cog, monkeypatch)

    with caplog.at_level(logging.INFO):
        deliver(cog, job("remind"))

    ((content, kwargs),) = channel.sent
    unix = int(START.timestamp())
    assert content == (
        f"**Game night** starts <t:{unix}:R>.\nhttps://discord.com/channels/11/22/9\n<@&700>"
    )
    allowed = kwargs["allowed_mentions"]
    assert allowed.everyone is False and allowed.users is False
    assert [role.id for role in allowed.roles] == [700]
    assert kwargs["nonce"] == "ev5.0"
    assert store.advances == [(1, 5, START, {"stage": "start"}, None)]
    assert "will not notify" not in caplog.text  # a mentionable role never trips the warning


def test_both_mode_pings_the_role_and_the_answers(monkeypatch: pytest.MonkeyPatch) -> None:
    cog, _, channel = setup(answers={10: "going"}, event=role_event(700, "both"))
    cast("Any", cog.bot).guilds[11] = make_guild(make_role(700))
    use(cog, monkeypatch)

    deliver(cog, job("remind"))

    ((content, kwargs),) = channel.sent
    unix = int(START.timestamp())
    assert content == (
        f"**Game night** starts <t:{unix}:R>.\nhttps://discord.com/channels/11/22/9\n<@&700> <@10>"
    )
    allowed = kwargs["allowed_mentions"]
    assert [user.id for user in allowed.users] == [10]
    assert [role.id for role in allowed.roles] == [700]


def test_attendees_mode_ignores_the_stored_role(monkeypatch: pytest.MonkeyPatch) -> None:
    cog, _, channel = setup(answers={10: "going"}, event=role_event(700, "attendees"))
    cast("Any", cog.bot).guilds[11] = make_guild(make_role(700))
    use(cog, monkeypatch)

    deliver(cog, job("remind"))

    ((content, kwargs),) = channel.sent
    assert content.endswith("<@10>")
    allowed = kwargs["allowed_mentions"]
    assert [user.id for user in allowed.users] == [10] and allowed.roles is False


def test_a_deleted_role_falls_back_to_the_answers(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    cog, _, channel = setup(answers={10: "going"}, event=role_event(700, "role"))
    cast("Any", cog.bot).guilds[11] = make_guild()  # the role is gone from the server
    use(cog, monkeypatch)
    with caplog.at_level(logging.INFO):
        deliver(cog, job("remind"))

    ((content, kwargs),) = channel.sent
    assert content.endswith("<@10>")
    assert kwargs["allowed_mentions"].roles is False
    messages = [record.getMessage() for record in caplog.records]
    assert "Event 1: the ping role 700 is gone; pinging the attendees instead" in messages


def test_a_deleted_role_with_no_answers_sends_nothing(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    cog, store, channel = setup(event=role_event(700, "role"))
    cast("Any", cog.bot).guilds[11] = make_guild()
    use(cog, monkeypatch)
    with caplog.at_level(logging.INFO):
        deliver(cog, job("remind"))

    assert channel.sent == []
    assert "the ping role 700 is gone" in caplog.text
    assert store.advances == [(1, 5, START, {"stage": "start"}, None)]


def test_a_vanished_server_falls_back_like_a_deleted_role(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    cog, _, channel = setup(answers={10: "going"}, event=role_event(700, "role"))
    # bot.guilds stays empty: the server itself is gone from the cache
    use(cog, monkeypatch)
    with caplog.at_level(logging.INFO):
        deliver(cog, job("remind"))

    ((content, _),) = channel.sent
    assert content.endswith("<@10>")
    assert "the ping role 700 is gone" in caplog.text


def test_a_quiet_role_is_sent_and_logged_when_aha_lacks_the_permission(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    # The jobs ``Channel`` is a plain Messageable: no ``permissions_for`` at all.
    role = make_role(700, mentionable=False)
    cog, _, channel = setup(answers={10: "going"}, event=role_event(700, "both"))
    cast("Any", cog.bot).guilds[11] = make_guild(role, me=Named())
    use(cog, monkeypatch)
    with caplog.at_level(logging.INFO):
        deliver(cog, job("remind"))

    ((content, kwargs),) = channel.sent
    assert "<@&700> <@10>" in content
    messages = [record.getMessage() for record in caplog.records]
    assert (
        "Event 1: the ping role 700 is not mentionable and Aha may not Mention "
        "Everyone; the ping will not notify" in messages
    )
    assert [role_id.id for role_id in kwargs["allowed_mentions"].roles] == [700]


def test_a_quiet_role_notifies_when_aha_may_mention_everyone(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    role = make_role(700, mentionable=False)
    channel = RoleChannel(discord.Permissions(mention_everyone=True))
    cog, _, _ = setup(answers={10: "going"}, event=role_event(700, "role"), channel=channel)
    cast("Any", cog.bot).guilds[11] = make_guild(role, me=Named())
    use(cog, monkeypatch)
    with caplog.at_level(logging.INFO):
        deliver(cog, job("remind"))

    assert "will not notify" not in caplog.text
    ((content, kwargs),) = channel.sent
    assert content.endswith("<@&700>")
    assert [role_id.id for role_id in kwargs["allowed_mentions"].roles] == [700]


def test_a_redelivered_reminder_keeps_its_nonce(monkeypatch: pytest.MonkeyPatch) -> None:
    store = FakeStore()
    store.events[1] = make_event(id=1, job_id=5, message_id=9)
    store.rsvps[(1, 10)] = Rsvp(10, "going", 0, "")
    channel = Channel()
    cog = make(store)
    cast("Any", cog.bot).channels[22] = channel

    async def stalled(*args: Any, **kwargs: Any) -> bool:
        return False  # the chain never moves on: the job is delivered again

    monkeypatch.setattr(store, "advance", stalled)
    use(cog, monkeypatch)

    deliver(cog, job("remind"))  # sent, but the advance did not commit
    deliver(cog, job("remind"))  # redelivered: Discord drops the repeat

    assert [kwargs["nonce"] for _, kwargs in channel.sent] == ["ev5.0", "ev5.0"]


def test_the_role_mention_reserves_room_in_the_first_chunk() -> None:
    ids = _ids(plain_ids=73, long_ids=0)
    # 72 mentions of 22 characters are 1584; a 24-character reserve leaves room for 71.
    assert [len(chunk) for chunk in _mention_chunks(ids, 24)] == [71, 2]
    assert [len(chunk) for chunk in _mention_chunks(ids)] == [72, 1]
    # Only the first chunk keeps the reserve; the rest fill to the full room.
    many = _ids(plain_ids=145, long_ids=0)
    assert [len(chunk) for chunk in _mention_chunks(many, 24)] == [71, 72, 2]
    # 64 plain and 8 long mentions are exactly 1600: the last one still fits unreserved.
    exact = [*_ids(plain_ids=64, long_ids=8), 10**18 + 7]
    assert [len(chunk) for chunk in _mention_chunks(exact)] == [72, 1]


@pytest.mark.parametrize(
    ("people", "split"),
    [
        # 64 plain and 7 long mentions are 1576; the 8th long one would make 1600, which the
        # reserve of 8 pushes out, and the 19-digit one rides along with it.
        ([*_ids(plain_ids=64, long_ids=8), 10**18 + 7], [71, 2]),
        # 68 plain and 4 long mentions are exactly 1592: they fit with the reserve, and only
        # the 18-digit one spills into the second message.
        ([*_ids(plain_ids=68, long_ids=4), 10**17 + 99], [72, 1]),
        # 67 plain and 4 long mentions are 1570; the 5th long one would make 1594, which the
        # reserve pushes out together with the 18-digit one.
        ([*_ids(plain_ids=67, long_ids=5), 10**17 + 98], [71, 2]),
    ],
)
def test_the_role_reserve_shapes_the_first_chunk(
    monkeypatch: pytest.MonkeyPatch, people: list[int], split: list[int]
) -> None:
    cog, _, channel = setup(answers=dict.fromkeys(people, "going"), event=role_event(700, "both"))
    cast("Any", cog.bot).guilds[11] = make_guild(make_role(700))
    use(cog, monkeypatch)

    deliver(cog, job("remind"))

    assert [len(users) for users in _sent_users(channel)] == split


def test_the_reminder_stays_silent_when_there_is_nothing_to_ping(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The guard of _remind: a mode that pings a role needs the role, and the attendees mode
    # never pings one. With nobody to ask, nothing goes out, but the chain still moves on (#201).
    announced: list[tuple[Any, list[int], int]] = []
    advanced: list[list[Any]] = []

    async def spy(pinged: Any, people: list[int], job_id: int) -> None:
        announced.append((pinged, people, job_id))

    for event in (role_event(None, "role"), role_event(700, "attendees")):
        store = FakeStore()
        store.events[1] = event
        cog = make(store)
        use(cog, monkeypatch)
        monkeypatch.setattr(cog, "_announce", spy)

        deliver(cog, job("remind"))
        advanced.append(store.advances)

    assert announced == []
    assert advanced == [[(1, 5, START, {"stage": "start"}, None)]] * 2
