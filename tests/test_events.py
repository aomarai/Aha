"""Offline tests for ``/event`` and its buttons and modals, with an in-memory event store."""

from __future__ import annotations

import asyncio
import inspect
import logging
import re
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any, cast
from zoneinfo import ZoneInfo

import discord
import pytest

from aha.cogs import events as events_module
from aha.cogs.events import (
    DEFAULT_LEAD,
    GUEST_LIMIT,
    MAX_LEAD,
    MAX_OPEN_GUILD,
    MAX_OPEN_HOST,
    CreateModal,
    EditModal,
    Events,
    GoingModal,
    RsvpButton,
    _format_lead,
    render,
    rsvp_view,
)
from aha.cogs.events import setup as events_setup
from aha.eventstore import (
    Event,
    EventChanges,
    EventConflictError,
    EventLimitError,
    EventStore,
    Rsvp,
    Summary,
)
from tests.helpers import (
    Named,
    StubBot,
    StubContext,
    StubInteraction,
    as_bot,
    as_context,
    as_interaction,
    http_error,
)

NOW = datetime(2026, 11, 28, 12, 0, tzinfo=UTC)
START = NOW + timedelta(days=3)


class FakeStore:
    """An in-memory stand-in for :class:`EventStore` keeping the same arguments and answers."""

    def __init__(self) -> None:
        self.events: dict[int, Event] = {}
        self.rsvps: dict[tuple[int, int], Rsvp] = {}
        self.created: list[dict[str, Any]] = []
        self.cancelled: list[int] = []
        self.purge_at: list[datetime] = []
        self.advances: list[tuple[Any, ...]] = []
        self.drops: list[tuple[int, int]] = []
        self.messages: dict[int, int] = {}
        self.edits: list[tuple[int, int, EventChanges, bool]] = []
        self.limit: EventLimitError | None = None
        self.next_id = 1
        self.vanish_after_create = False

    async def create(self, **kwargs: Any) -> int:
        if self.limit is not None:
            raise self.limit
        self.created.append(kwargs)
        event_id = self.next_id
        self.next_id += 1
        if not self.vanish_after_create:
            self.events[event_id] = make_event(
                id=event_id,
                guild_id=kwargs["guild_id"],
                channel_id=kwargs["channel_id"],
                host_id=kwargs["host_id"],
                title=kwargs["title"],
                description=kwargs["description"],
                starts_at=kwargs["starts_at"],
                locale=kwargs["locale"],
                zone=kwargs["zone"],
                ping_role_id=kwargs.get("ping_role_id"),
                ping_mode=kwargs.get("ping_mode", "attendees"),
            )
        return event_id

    async def set_message(self, event_id: int, message_id: int) -> None:
        self.messages[event_id] = message_id
        self.events[event_id] = replace_event(self.events[event_id], message_id=message_id)

    async def get(self, event_id: int) -> Event | None:
        return self.events.get(event_id)

    async def list_upcoming(self, guild_id: int, limit: int) -> list[Event]:
        found = [e for e in self.events.values() if e.guild_id == guild_id and e.status == "open"]
        return sorted(found, key=lambda e: e.starts_at)[:limit]

    async def list_for_user(
        self, user_id: int, guild_id: int, limit: int
    ) -> list[tuple[Event, Rsvp]]:
        known = {"going", "maybe", "no"}
        return [
            (self.events[event_id], rsvp)
            for (event_id, who), rsvp in self.rsvps.items()
            if who == user_id
            and self.events[event_id].guild_id == guild_id
            and rsvp.response in known
        ][:limit]

    async def set_rsvp(
        self, event_id: int, user_id: int, response: str, *, guests: int = 0, note: str = ""
    ) -> bool:
        event = self.events.get(event_id)
        if event is None or event.status != "open":
            return False
        self.rsvps[(event_id, user_id)] = Rsvp(user_id, response, guests, note)
        return True

    async def summary(self, event_id: int) -> Summary:
        mine = [r for (e, _), r in self.rsvps.items() if e == event_id]
        return Summary(
            going=[r for r in mine if r.response == "going"],
            maybe=[r for r in mine if r.response == "maybe"],
            no=[r for r in mine if r.response == "no"],
        )

    async def advance(
        self,
        event_id: int,
        expected_job_id: int,
        run_at: datetime,
        payload: dict[str, Any],
        *,
        status: str | None = None,
    ) -> bool:
        event = self.events.get(event_id)
        if event is None or event.job_id != expected_job_id:
            return False
        self.advances.append((event_id, expected_job_id, run_at, payload, status))
        self.events[event_id] = replace_event(
            event, job_id=expected_job_id + 100, status=status or event.status
        )
        return True

    async def drop(self, event_id: int, expected_job_id: int) -> bool:
        event = self.events.get(event_id)
        if event is None or event.job_id != expected_job_id:
            return False
        self.drops.append((event_id, expected_job_id))
        del self.events[event_id]
        return True

    async def cancel(self, event_id: int, purge_at: datetime) -> Event | None:
        event = self.events.get(event_id)
        if event is None or event.status != "open":
            return None
        self.cancelled.append(event_id)
        self.purge_at.append(purge_at)
        self.events[event_id] = replace_event(event, status="cancelled", job_id=None)
        return self.events[event_id]

    async def edit(
        self, event_id: int, version: int, changes: EventChanges, reschedule: bool
    ) -> Event | None:
        event = self.events.get(event_id)
        if event is None or event.status != "open":
            return None
        if event.version != version:
            raise EventConflictError(f"event {event_id} moved past version {version}")
        self.edits.append((event_id, version, changes, reschedule))
        job_id = (event.job_id or 0) + 1000 if reschedule else event.job_id
        updated = replace_event(
            event,
            title=changes.title,
            description=changes.description,
            starts_at=changes.starts_at,
            lead_seconds=changes.lead_seconds,
            zone=changes.zone,
            ping_role_id=changes.ping_role_id,
            ping_mode=changes.ping_mode,
            version=event.version + 1,
            job_id=job_id,
        )
        self.events[event_id] = updated
        return updated


def make_event(**changes: Any) -> Event:
    values: dict[str, Any] = {
        "id": 1,
        "guild_id": 11,
        "channel_id": 22,
        "message_id": None,
        "host_id": 33,
        "title": "Game night",
        "description": "Bring snacks",
        "starts_at": START,
        "lead_seconds": 3600,
        "status": "open",
        "locale": "en-US",
        "zone": None,
        "ping_role_id": None,
        "ping_mode": "attendees",
        "version": 0,
        "job_id": 5,
    }
    values.update(changes)
    return Event(**values)


def make_role(
    role_id: int = 700,
    name: str = "Veterans",
    *,
    managed: bool = False,
    mentionable: bool = True,
) -> Any:
    """A stand-in for a server role (#201); ``mentionable`` drives the ping rule."""
    return Named(
        id=role_id,
        name=name,
        managed=managed,
        mentionable=mentionable,
        mention=f"<@&{role_id}>",
        guild=Named(id=11),
    )


def make_guild(*roles: Any, everyone: Any | None = None, me: Any | None = None) -> Any:
    """A stand-in for the event's server: ``get_role`` looks a role up by id."""
    everyone = everyone if everyone is not None else make_role(101, "@everyone", mentionable=False)
    guild: Any = Named(id=11, shard_id=2, roles=[*roles, everyone], default_role=everyone, me=me)
    guild.get_role = lambda role_id: next((r for r in guild.roles if r.id == role_id), None)
    return guild


class RoleChannel(discord.abc.GuildChannel, discord.abc.Messageable):
    """A channel that passes the ``isinstance`` checks of #201, records sends and reports its
    permissions to the bot (#201 checks ``permissions_for``).
    """

    def __init__(self, allowed: discord.Permissions | None = None) -> None:
        self.allowed = allowed if allowed is not None else discord.Permissions.none()
        self.sent: list[tuple[str, dict[str, Any]]] = []

    async def _get_channel(self) -> Any:  # pragma: no cover - not used
        return self

    async def send(self, content: str | None = None, **kwargs: Any) -> Any:
        self.sent.append((cast("str", content), kwargs))
        return Named(id=1)

    def permissions_for(self, member: Any) -> discord.Permissions:
        assert member is not None  # #201 asks for the bot's member, never for nobody
        return self.allowed


def replace_event(event: Event, **changes: Any) -> Event:
    return make_event(**{**{f: getattr(event, f) for f in event.__slots__}, **changes})


class Posted:
    """The message Discord reports for the card the bot posted."""

    id = 9001


class EventInteraction(StubInteraction):
    """A stub that also models modals, the original response and the cog lookup."""

    def __init__(self, cog: Events | None, *, user_id: int = 33, done: bool = False) -> None:
        super().__init__(user_id=user_id, done=done)
        self.modals: list[Any] = []
        self.fail_send = False
        cast("Any", self.user).guild_permissions = discord.Permissions.none()
        # What #201's role checks read off the interaction: the invoker's permissions in the
        # channel, and the channel itself (for the bot's permissions).
        self.permissions = discord.Permissions.none()
        self.channel: Any = RoleChannel()
        self.client = Named(shard_count=1, get_cog=lambda name: cog if name == "Events" else None)
        outer = self
        plain_send = self.response.send_message

        class _Response:
            def is_done(self) -> bool:
                return outer._response_done or done

            async def send_message(self, content: str | None, **kwargs: Any) -> None:
                if outer.fail_send:
                    raise http_error()
                outer._response_done = True
                await plain_send(content, **kwargs)

            async def edit_message(self, **kwargs: Any) -> None:
                outer._response_done = True
                outer.edited.append(kwargs)

            async def send_modal(self, modal: Any) -> None:
                outer._response_done = True
                outer.modals.append(modal)

            async def defer(self, **kwargs: Any) -> None:
                outer._response_done = True
                outer.deferred.append(bool(kwargs.get("ephemeral", False)))

        self._response_done = False
        self.response = _Response()  # type: ignore[assignment]

    async def original_response(self) -> Posted:
        return Posted()

    async def edit_original_response(self, **kwargs: Any) -> None:
        self.edited.append(kwargs)


def make(store: FakeStore | None = None, *, bot_db: bool = True) -> Events:
    bot: Any = Named(
        db=Named() if bot_db else None,
        channels={},
        guilds={},
        fetch_error=None,
    )
    bot.get_channel = lambda channel_id: bot.channels.get(channel_id)
    bot.get_guild = lambda guild_id: bot.guilds.get(guild_id)

    async def fetch_channel(channel_id: int) -> Any:
        if bot.fetch_error is not None:
            raise bot.fetch_error
        return bot.channels[channel_id]

    bot.fetch_channel = fetch_channel
    return Events(cast("Any", bot), cast("Any", store) if store is not None else None)


def use(cog: Events, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(events_module, "utcnow", lambda: NOW)


def run(coro: Awaitable[Any]) -> Any:
    async def go() -> Any:
        return await coro

    return asyncio.run(go())


def body(interaction: StubInteraction, index: int = 0) -> str:
    kwargs = interaction.sent[index][2]
    return cast("str", kwargs["embed"].description)


def command(cog: Events, name: str, ctx: StubContext, *args: Any) -> None:
    callback = cast("Any", getattr(Events, name).callback)
    run(callback(cog, as_context(ctx), *args))


def text(ctx: StubContext) -> str:
    ((_, kwargs),) = ctx.replies
    return cast("str", kwargs["embed"].description)


# ----------------------------------------------------------------------------- the real store


def test_the_fake_store_has_the_real_signatures() -> None:
    for name in (
        "create",
        "set_message",
        "get",
        "list_upcoming",
        "list_for_user",
        "set_rsvp",
        "summary",
        "cancel",
        "edit",
        "advance",
        "drop",
    ):
        real = inspect.signature(getattr(EventStore, name))
        fake = inspect.signature(getattr(FakeStore, name))
        assert list(real.parameters) == list(fake.parameters) or name == "create", name
    assert set(inspect.signature(EventStore.create).parameters) >= {
        "guild_id",
        "channel_id",
        "host_id",
        "title",
        "description",
        "starts_at",
        "lead_seconds",
        "locale",
        "zone",
        "ping_role_id",
        "ping_mode",
        "run_at",
        "payload",
        "guild_limit",
        "host_limit",
    }


# ----------------------------------------------------------------------------- the card


def people(count: int, **fields: Any) -> list[Rsvp]:
    return [
        Rsvp(100_000_000_000_000_000 + n, "going", fields.get("guests", 0), fields.get("note", ""))
        for n in range(count)
    ]


def fields_of(embed: discord.Embed) -> dict[str, str]:
    return {f.name or "": f.value or "" for f in embed.fields}


def test_the_card_shows_what_is_stored() -> None:
    summary = Summary(
        going=[Rsvp(1, "going", 2, "late"), Rsvp(2, "going", 0, "")],
        maybe=[Rsvp(3, "maybe", 0, "")],
        no=[],
    )

    card = render(make_event(), summary)

    assert card.title == "Game night"
    assert card.description == "Bring snacks"
    unix = int(START.timestamp())
    fields = fields_of(card)
    assert fields["When"] == f"<t:{unix}:F> (<t:{unix}:R>)"
    assert fields["Host"] == "<@33>"
    assert fields["Going (4)"] == "<@1> (+2) · late\n<@2>"  # two people and two guests
    assert fields["Maybe (1)"] == "<@3>"
    assert fields["Can't go (0)"] == "Nobody yet"


def test_untrusted_text_is_neutralised() -> None:
    event = make_event(
        title="**Party** @everyone", description="[x](http://evil) <@&123456789012345678>"
    )
    summary = Summary(going=[Rsvp(1, "going", 0, "@everyone `x` **b**")], maybe=[], no=[])

    card = render(event, summary)

    assert "@everyone" not in (card.title or "") or "​" in (card.title or "")
    assert "**Party**" not in (card.title or "")
    assert "<@&123456789012345678>" not in (card.description or "")
    assert "@everyone" not in fields_of(card)["Going (1)"] or "​" in fields_of(card)["Going (1)"]


def test_a_long_list_of_people_is_cut_to_fit_a_field_with_a_count() -> None:
    card = render(make_event(), Summary(going=people(120), maybe=[], no=[]))

    value = fields_of(card)["Going (120)"]
    assert len(value) <= 1024
    shown = value.count("<@")
    assert 0 < shown < 120
    assert value.endswith(f"+{120 - shown} more")


@pytest.mark.parametrize(
    ("status", "notice", "color_is_warning"),
    [
        ("cancelled", "This event was cancelled.", True),
        ("started", "This event has started.", False),
    ],
)
def test_a_closed_event_says_so(status: str, notice: str, color_is_warning: bool) -> None:
    card = render(make_event(status=status), Summary([], [], []))

    assert (card.description or "").startswith(f"**{notice}**")
    assert (card.color == discord.Colour(0xFEE75C)) is color_is_warning


def test_a_status_this_revision_does_not_know_renders_like_an_open_event() -> None:
    card = render(make_event(status="rescheduled"), Summary([], [], []))

    assert (card.description or "") == "Bring snacks"  # no cancelled/started notice
    assert card.color != discord.Colour(0xFEE75C)  # not the warning color

    # and the redraw this pod does for a non-open event never re-attaches the RSVP buttons
    store = FakeStore()
    store.events[1] = make_event(id=1, message_id=5, status="rescheduled")
    cog = make(store)
    channel = FakeChannel()
    bot = cast("Any", cog.bot)
    bot.channels[22] = channel
    # refresh_card's default is buttons=False: a non-open redraw carries no button view
    run(cog.refresh_card(store.events[1]))
    assert channel.edits[0]["view"] is None


def test_the_card_is_drawn_in_the_language_of_the_event() -> None:
    card = render(make_event(), Summary([], [], []), "de")

    assert "Wann" in fields_of(card)


# ----------------------------------------------------------------------------- buttons


def test_the_buttons_survive_a_restart_because_the_custom_id_is_everything() -> None:
    async def go() -> None:
        view = rsvp_view(41, "de")
        assert [item.custom_id for item in view.children if hasattr(item, "custom_id")] == [
            "aha:rsvp:going:41",
            "aha:rsvp:maybe:41",
            "aha:rsvp:no:41",
        ]
        for item in view.children:
            assert isinstance(item, RsvpButton)
            match = RsvpButton.__discord_ui_compiled_template__.fullmatch(item.item.custom_id or "")
            assert match is not None
            rebuilt = await RsvpButton.from_custom_id(
                as_interaction(StubInteraction()), cast("Any", Named()), match
            )
            assert (rebuilt.answer, rebuilt.event_id) == (item.answer, item.event_id)

    run(go())


def test_the_template_rejects_other_custom_ids() -> None:
    template = RsvpButton.__discord_ui_compiled_template__
    assert re.fullmatch(template, "aha:rsvp:going:7")
    for bad in ("aha:rsvp:perhaps:7", "aha:rsvp:going:", "aha:rsvp:going:x", "aha:voice:pause:7"):
        assert not re.fullmatch(template, bad)


def test_going_opens_the_modal_before_touching_anything_else() -> None:
    async def go() -> EventInteraction:
        interaction = EventInteraction(None)  # no cog is needed to open the modal
        await RsvpButton("going", 41).callback(as_interaction(interaction))
        return interaction

    interaction = run(go())

    (modal,) = interaction.modals
    assert isinstance(modal, GoingModal) and modal.event_id == 41
    assert interaction.sent == [] and interaction.edited == []


def test_maybe_and_cannot_answer_at_once() -> None:
    store = FakeStore()
    store.events[41] = make_event(id=41)
    cog = make(store)

    for answer in ("maybe", "no"):
        interaction = EventInteraction(cog, user_id=77)
        run(RsvpButton(answer, 41).callback(as_interaction(interaction)))
        assert store.rsvps[(41, 77)].response == answer
        (edited,) = interaction.edited
        assert isinstance(edited["embed"], discord.Embed)
        assert "view" not in edited  # the buttons stay as they are


def test_a_click_without_the_cog_says_events_are_off() -> None:
    interaction = EventInteraction(None)

    run(RsvpButton("maybe", 41).callback(as_interaction(interaction)))

    assert body(interaction) == "Events are not available right now."


# ----------------------------------------------------------------------------- the Going modal


def submit_going(
    cog: Events | None, guests: str | None, note: str | None, *, user_id: int = 77
) -> EventInteraction:
    interaction = EventInteraction(cog, user_id=user_id)

    async def go() -> None:
        modal = GoingModal(41)
        modal.guests_input._value = guests  # a TextInput holds what the user typed here
        modal.note_input._value = note
        await modal.on_submit(as_interaction(interaction))

    run(go())
    return interaction


def test_going_records_guests_and_a_tidy_note() -> None:
    store = FakeStore()
    store.events[41] = make_event(id=41)

    interaction = submit_going(make(store), " 3 ", "  I'll\n bring   chips ")

    assert store.rsvps[(41, 77)] == Rsvp(77, "going", 3, "I'll bring chips")
    (edited,) = interaction.edited
    assert "Going (4)" in fields_of(edited["embed"])
    assert body(interaction) == "You're going to **Game night**."
    assert interaction.sent[0][2]["ephemeral"] is True


@pytest.mark.parametrize("empty", [None, "", "  "])
def test_an_empty_guest_count_means_none(empty: str | None) -> None:
    store = FakeStore()
    store.events[41] = make_event(id=41)

    submit_going(make(store), empty, None)

    assert store.rsvps[(41, 77)] == Rsvp(77, "going", 0, "")


@pytest.mark.parametrize("bad", ["10", "x", "-1", "1.5", "٣", "99"])
def test_a_guest_count_that_is_not_0_to_9_is_refused_privately(bad: str) -> None:
    store = FakeStore()
    store.events[41] = make_event(id=41)

    interaction = submit_going(make(store), bad, "hi")

    assert store.rsvps == {}
    assert body(interaction) == f"Guests must be a whole number from 0 to {GUEST_LIMIT}."
    assert interaction.sent[0][2]["ephemeral"] is True


def test_the_guest_limit_itself_is_accepted() -> None:
    store = FakeStore()
    store.events[41] = make_event(id=41)

    submit_going(make(store), str(GUEST_LIMIT), "")

    assert store.rsvps[(41, 77)].guests == GUEST_LIMIT


def test_going_without_the_cog_says_events_are_off() -> None:
    interaction = submit_going(None, "1", "")

    assert body(interaction) == "Events are not available right now."


def test_a_modal_that_fails_still_answers_the_person(caplog: pytest.LogCaptureFixture) -> None:
    store = FakeStore()
    store.events[41] = make_event(id=41)
    cog = make(store)

    async def boom(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("database fell over")

    cog.answer = boom  # type: ignore[method-assign]
    with caplog.at_level(logging.ERROR):
        interaction = submit_going(cog, "1", "")

    assert body(interaction) == "Something went wrong. Please try again."
    assert "Answering Going failed" in caplog.text


def test_failing_to_apologise_is_only_logged(caplog: pytest.LogCaptureFixture) -> None:
    store = FakeStore()
    cog = make(store)

    async def boom(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("x")

    cog.answer = boom  # type: ignore[method-assign]
    interaction = EventInteraction(cog)
    interaction.fail_send = True

    async def go() -> None:
        modal = GoingModal(41)
        modal.guests_input._value = "1"
        modal.note_input._value = ""
        with caplog.at_level(logging.WARNING):
            await modal.on_submit(as_interaction(interaction))

    run(go())

    assert "Could not tell the user" in caplog.text


# ----------------------------------------------------------------------------- answering


def test_answering_a_missing_closed_or_foreign_event_is_refused_privately() -> None:
    store = FakeStore()
    store.events[1] = make_event(id=1, status="started")
    store.events[2] = make_event(id=2, guild_id=99)
    cog = make(store)

    for event_id, message in (
        (404, "This event does not exist any more."),
        (1, "This event is not taking answers any more."),
        (2, "This event is not taking answers any more."),
    ):
        interaction = EventInteraction(cog)
        run(cog.answer(as_interaction(interaction), event_id, "no"))
        assert body(interaction) == message
        assert interaction.sent[0][2]["ephemeral"] is True
        assert interaction.edited == []
    assert store.rsvps == {}


def test_answering_without_a_store_says_events_are_off() -> None:
    cog = make(None, bot_db=False)
    interaction = EventInteraction(cog)

    run(cog.answer(as_interaction(interaction), 1, "no"))

    assert body(interaction) == "Events are not available right now."


def test_the_private_confirmation_names_the_answer() -> None:
    store = FakeStore()
    store.events[41] = make_event(id=41, title="**Big** night")
    cog = make(store)

    for answer, expected in (
        ("maybe", "You might go to"),
        ("no", "You can't go to"),
        ("going", "You're going to"),
    ):
        interaction = EventInteraction(cog)
        run(cog.answer(as_interaction(interaction), 41, answer))
        assert body(interaction).startswith(expected)
        assert "**Big**" not in body(interaction)


# ----------------------------------------------------------------------------- /event


def slash(ctx: StubContext | None = None) -> StubContext:
    ctx = ctx or StubContext()
    ctx.interaction = EventInteraction(None)
    return ctx


def test_the_command_opens_the_create_modal_with_the_lead_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cog = make(FakeStore())
    ctx = slash()

    command(cog, "event", ctx, "30m")

    (modal,) = ctx.interaction.modals
    assert isinstance(modal, CreateModal) and modal.lead == timedelta(minutes=30)
    assert ctx.replies == []


def test_the_default_lead_is_an_hour() -> None:
    cog = make(FakeStore())
    ctx = slash()

    command(cog, "event", ctx)  # the callback's own default is not applied by the helper

    assert timedelta(hours=1) == DEFAULT_LEAD


@pytest.mark.parametrize("lead", ["soon", "", "9d", "8d"])
def test_a_bad_lead_is_refused_before_the_modal(lead: str) -> None:
    cog = make(FakeStore())
    ctx = slash()

    command(cog, "event", ctx, lead)

    assert ctx.interaction.modals == []
    assert text(ctx).startswith("`lead` must be a length of time up to 7d")


def test_the_longest_lead_is_accepted() -> None:
    cog = make(FakeStore())
    ctx = slash()

    command(cog, "event", ctx, "7d")

    assert ctx.interaction.modals[0].lead == MAX_LEAD


def test_a_message_invocation_is_told_to_use_the_slash_command() -> None:
    cog = make(FakeStore())
    ctx = StubContext()

    command(cog, "event", ctx, "1h")

    assert text(ctx) == "Use the slash command `/event` to create an event."


def test_every_command_says_so_without_a_database() -> None:
    cog = make(None, bot_db=False)
    for name in ("event", "events", "myevents"):
        ctx = slash()
        command(cog, name, ctx, *(("1h",) if name == "event" else ()))
        assert text(ctx) == "Events need a database, which this deployment does not have."
    for name in ("cancelevent", "editevent"):
        ctx = slash()
        command(cog, name, ctx, "1")
        assert text(ctx).startswith("Events need a database")


# ----------------------------------------------------------------------------- creating


def submit_create(
    cog: Events | None,
    *,
    title: str = "Game night",
    when: str = "3d",
    zone: str = "UTC",
    description: str = "Bring snacks",
    lead: timedelta = DEFAULT_LEAD,
    role_id: int | None = None,
    ping_mode: str = "attendees",
    interaction: EventInteraction | None = None,
) -> EventInteraction:
    interaction = interaction or EventInteraction(cog, user_id=33)

    async def go() -> None:
        modal = CreateModal(lead, role_id=role_id, ping_mode=ping_mode)
        modal.name_input._value = title
        modal.when_input._value = when
        modal.zone_input._value = zone
        modal.description_input._value = description
        await modal.on_submit(as_interaction(interaction))

    run(go())
    return interaction


def test_a_valid_form_creates_the_event_and_posts_its_card(monkeypatch: pytest.MonkeyPatch) -> None:
    store = FakeStore()
    cog = make(store)
    use(cog, monkeypatch)

    interaction = submit_create(
        cog, title="  Game   night ", when="2026-12-05 19:30", zone="europe/berlin"
    )

    (created,) = store.created
    assert created["guild_id"] == 11 and created["channel_id"] == 22 and created["host_id"] == 33
    assert created["title"] == "Game night"
    assert created["starts_at"] == datetime(2026, 12, 5, 18, 30, tzinfo=UTC)
    assert created["lead_seconds"] == 3600
    assert created["zone"] == "Europe/Berlin"  # the canonical IANA name, not what was typed
    assert (created["guild_limit"], created["host_limit"]) == (MAX_OPEN_GUILD, MAX_OPEN_HOST)
    assert created["payload"] == {"stage": "remind"}
    assert created["run_at"] == datetime(2026, 12, 5, 17, 30, tzinfo=UTC)
    kind, _, kwargs = interaction.sent[0]
    assert kind == "response" and "ephemeral" in kwargs and kwargs["ephemeral"] is False
    assert kwargs["embed"].title == "Game night"
    assert [item.custom_id for item in kwargs["view"].children] == [
        "aha:rsvp:going:1",
        "aha:rsvp:maybe:1",
        "aha:rsvp:no:1",
    ]
    assert store.messages == {1: Posted.id}


def test_an_event_starting_before_the_reminder_would_go_out_skips_the_reminder(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = FakeStore()
    cog = make(store)
    use(cog, monkeypatch)

    submit_create(cog, when="30m", lead=timedelta(hours=1))

    (created,) = store.created
    assert created["payload"] == {"stage": "start"}
    assert created["run_at"] == created["starts_at"] == NOW + timedelta(minutes=30)


@pytest.mark.parametrize(
    ("when", "zone", "title", "message"),
    [
        ("whenever", "UTC", "x", "I could not read that date"),
        ("2020-01-01 10:00", "UTC", "x", "The event must start at least a minute from now."),
        ("500d", "UTC", "x", "The event must start within a year."),
        ("3d", "Mars/Base", "x", "I don't know that timezone"),
        ("3d", "UTC", "", "Give the event a title."),
    ],
)
def test_a_bad_form_creates_nothing_and_says_why_privately(
    monkeypatch: pytest.MonkeyPatch, when: str, zone: str, title: str, message: str
) -> None:
    store = FakeStore()
    cog = make(store)
    use(cog, monkeypatch)

    interaction = submit_create(cog, when=when, zone=zone, title=title)

    assert store.created == []
    assert body(interaction).startswith(message)
    assert interaction.sent[0][2]["ephemeral"] is True


@pytest.mark.parametrize(
    ("scope", "message"),
    [
        ("guild", "This server already has 25 open events. Cancel one first."),
        ("host", "You already host 25 open events. Cancel one first."),
    ],
)
def test_a_full_server_or_host_is_told_so(
    monkeypatch: pytest.MonkeyPatch, scope: str, message: str
) -> None:
    store = FakeStore()
    store.limit = EventLimitError(scope, 25)
    cog = make(store)
    use(cog, monkeypatch)

    interaction = submit_create(cog)

    assert body(interaction) == message


def test_a_card_that_cannot_be_posted_cancels_the_event(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    store = FakeStore()
    cog = make(store)
    use(cog, monkeypatch)
    interaction = EventInteraction(cog)
    interaction.fail_send = True

    with caplog.at_level(logging.WARNING):
        submit_create(cog, interaction=interaction)

    assert store.cancelled == [1]
    assert store.messages == {}
    assert "Could not post the card of event 1" in caplog.text


def test_an_event_that_vanished_at_once_is_reported(monkeypatch: pytest.MonkeyPatch) -> None:
    store = FakeStore()
    store.vanish_after_create = True
    cog = make(store)
    use(cog, monkeypatch)

    interaction = submit_create(cog)

    assert body(interaction) == "Something went wrong. Please try again."


def test_creating_in_a_dm_or_without_a_store_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    cog = make(None, bot_db=False)
    use(cog, monkeypatch)
    interaction = EventInteraction(cog)

    run(
        cog.create(
            as_interaction(interaction),
            title="x",
            when="3d",
            zone="UTC",
            description="",
            lead=DEFAULT_LEAD,
        )
    )
    assert body(interaction).startswith("Events need a database")

    store = FakeStore()
    cog = make(store)
    dm = EventInteraction(cog)
    dm.guild_id = None
    run(
        cog.create(
            as_interaction(dm), title="x", when="3d", zone="UTC", description="", lead=DEFAULT_LEAD
        )
    )
    assert store.created == []


def test_the_create_modal_without_the_cog_says_events_are_off() -> None:
    interaction = submit_create(None)

    assert body(interaction) == "Events are not available right now."


def test_a_create_that_crashes_is_logged_and_answered(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    class Broken(FakeStore):
        async def create(self, **kwargs: Any) -> int:
            raise RuntimeError("db gone")

    cog = make(Broken())
    use(cog, monkeypatch)

    with caplog.at_level(logging.ERROR):
        interaction = submit_create(cog)

    assert body(interaction) == "Something went wrong. Please try again."
    assert "Creating an event failed" in caplog.text


def test_the_modals_fit_discords_limits() -> None:
    async def go() -> None:
        for modal in (
            CreateModal(DEFAULT_LEAD),
            GoingModal(1),
            CreateModal(DEFAULT_LEAD, "de"),
            EditModal(make_event()),
            EditModal(make_event(zone="Europe/Berlin"), "de"),
        ):
            assert len(modal.title) <= 45
            assert len(modal.children) <= 5
            for item in modal.children:
                assert isinstance(item, discord.ui.Label)
                assert len(item.text) <= 45
                assert isinstance(item.component, discord.ui.TextInput)
                assert len(item.component.placeholder or "") <= 100

    run(go())


# ----------------------------------------------------------------------------- lists


def sees(ctx: StubContext, *, hidden: tuple[int, ...] = ()) -> None:
    """Give the context's server a channel lookup; channels in ``hidden`` are not viewable."""

    class _Channel:
        def __init__(self, channel_id: int) -> None:
            self.id = channel_id

        def permissions_for(self, member: Any) -> discord.Permissions:
            return discord.Permissions(view_channel=self.id not in hidden)

    cast("Any", ctx.guild).get_channel_or_thread = lambda channel_id: (
        None if channel_id == 404 else _Channel(channel_id)
    )


def test_the_server_list_shows_upcoming_events_privately() -> None:
    store = FakeStore()
    store.events[1] = make_event(
        id=1, title="Later", starts_at=START + timedelta(days=1), message_id=5
    )
    store.events[2] = make_event(id=2, title="**Soon**", message_id=None)
    store.events[3] = make_event(id=3, guild_id=99)
    store.events[4] = make_event(id=4, status="cancelled")
    cog = make(store)
    ctx = StubContext()

    sees(ctx)
    command(cog, "events", ctx)

    ((_, kwargs),) = ctx.replies
    assert kwargs["ephemeral"] is True and kwargs["embed"].title == "Upcoming events"
    lines = kwargs["embed"].description.split("\n")
    assert len(lines) == 2
    assert lines[0].startswith(
        "\\*\\*Soon\\*\\* · <t:"
    )  # earliest first, text neutralised, no link
    assert lines[1].startswith("[Later](https://discord.com/channels/11/22/5) · <t:")


def test_an_empty_server_list_says_so() -> None:
    cog = make(FakeStore())
    ctx = StubContext()

    sees(ctx)
    command(cog, "events", ctx)

    assert text(ctx).startswith("No upcoming events.")


def test_my_events_lists_my_answers() -> None:
    store = FakeStore()
    store.events[1] = make_event(id=1, title="One")
    store.events[2] = make_event(id=2, title="Two", guild_id=99)
    store.rsvps[(1, 33)] = Rsvp(33, "going", 2, "")
    store.rsvps[(2, 33)] = Rsvp(33, "maybe", 0, "")
    cog = make(store)
    ctx = StubContext()

    sees(ctx)
    command(cog, "myevents", ctx)

    ((_, kwargs),) = ctx.replies
    assert kwargs["embed"].title == "Your answers"
    assert kwargs["embed"].description.endswith(" · **Going** (+2)")
    assert "Two" not in kwargs["embed"].description


def test_my_events_when_there_is_nothing() -> None:
    cog = make(FakeStore())
    ctx = StubContext()

    sees(ctx)
    command(cog, "myevents", ctx)

    assert text(ctx) == "You have not answered any upcoming event."


def test_a_list_in_a_dm_does_nothing() -> None:
    cog = make(FakeStore())
    for name in ("events", "myevents", "cancelevent", "editevent"):
        ctx = StubContext(guild=False)
        command(cog, name, ctx, *(("1",) if name in ("cancelevent", "editevent") else ()))
        assert ctx.replies == []


# ----------------------------------------------------------------------------- cancelling


def cancel_ctx(*, user_id: int = 33, manage: bool = False) -> StubContext:
    ctx = StubContext()
    author: Any = ctx.author
    author.id = user_id
    author.guild_permissions = discord.Permissions(manage_events=manage)
    return ctx


def test_the_host_cancels_their_event_and_the_card_is_redrawn() -> None:
    store = FakeStore()
    store.events[1] = make_event(id=1, message_id=5)
    cog = make(store)
    edits: list[dict[str, Any]] = []

    class Channel(discord.abc.Messageable):
        async def _get_channel(self) -> Any:  # pragma: no cover - not used
            return self

        async def fetch_message(self, message_id: int) -> Any:
            async def edit(**kwargs: Any) -> None:
                edits.append(kwargs)

            return Named(id=message_id, edit=edit)

    cast("Any", cog.bot).channels[22] = Channel()
    ctx = cancel_ctx()

    command(cog, "cancelevent", ctx, "1")

    assert store.cancelled == [1]
    assert text(ctx) == "Cancelled **Game night**."
    (edit,) = edits
    assert edit["view"] is None and "cancelled" in edit["embed"].description
    assert_no_pings(edit["allowed_mentions"])


def assert_no_pings(allowed: discord.AllowedMentions) -> None:
    assert allowed.everyone is False and allowed.users is False and allowed.roles is False


def test_someone_with_manage_events_may_cancel_anyones_event() -> None:
    store = FakeStore()
    store.events[1] = make_event(id=1, host_id=500)
    cog = make(store)
    ctx = cancel_ctx(user_id=77, manage=True)

    command(cog, "cancelevent", ctx, "1")

    assert store.cancelled == [1]


def test_anyone_else_is_refused() -> None:
    store = FakeStore()
    store.events[1] = make_event(id=1, host_id=500)
    cog = make(store)
    ctx = cancel_ctx(user_id=77)

    command(cog, "cancelevent", ctx, "1")

    assert store.cancelled == []
    assert text(ctx) == "Only the host or someone with Manage Events can cancel this event."


@pytest.mark.parametrize("value", ["abc", "", "99", "2", "3"])
def test_an_unknown_foreign_or_closed_event_cannot_be_cancelled(value: str) -> None:
    store = FakeStore()
    store.events[2] = make_event(id=2, guild_id=99)
    store.events[3] = make_event(id=3, status="cancelled")
    cog = make(store)
    ctx = cancel_ctx(manage=True)

    command(cog, "cancelevent", ctx, value)

    assert text(ctx) == "I can't find an open event like that here."
    assert store.cancelled == []


def test_a_cancel_that_loses_a_race_says_the_event_is_gone() -> None:
    store = FakeStore()
    store.events[1] = make_event(id=1)

    async def lost(event_id: int, purge_at: datetime) -> None:
        return None

    store.cancel = lost  # type: ignore[method-assign]
    cog = make(store)
    ctx = cancel_ctx()

    command(cog, "cancelevent", ctx, "1")

    assert text(ctx) == "I can't find an open event like that here."


def autocomplete(
    cog: Events, current: str, *, user_id: int = 33, manage: bool = False
) -> list[Any]:
    interaction = EventInteraction(cog, user_id=user_id)
    cast("Any", interaction.user).guild_permissions = discord.Permissions(manage_events=manage)
    return cast(
        "list[Any]", run(cast("Any", cog).cancel_autocomplete(as_interaction(interaction), current))
    )


def test_the_picker_offers_only_events_the_person_may_cancel() -> None:
    store = FakeStore()
    store.events[1] = make_event(id=1, title="Mine")
    store.events[2] = make_event(id=2, title="Theirs", host_id=500)
    cog = make(store)

    assert [c.value for c in autocomplete(cog, "")] == ["1"]
    assert [c.value for c in autocomplete(cog, "", manage=True)] == ["1", "2"]
    assert [c.value for c in autocomplete(cog, "THEI", manage=True)] == ["2"]
    assert autocomplete(cog, "zzz", manage=True) == []
    assert autocomplete(cog, "")[0].name == f"Mine · {START:%Y-%m-%d %H:%M} UTC"


def test_the_picker_never_offers_more_than_discord_shows() -> None:
    store = FakeStore()
    for n in range(1, 41):
        store.events[n] = make_event(id=n, title=f"Event {n}")

    assert len(autocomplete(make(store), "")) == 25


def test_the_picker_is_empty_without_a_store_or_outside_a_server() -> None:
    assert autocomplete(make(None, bot_db=False), "") == []
    cog = make(FakeStore())
    interaction = EventInteraction(cog)
    interaction.guild_id = None
    assert run(cast("Any", cog).cancel_autocomplete(as_interaction(interaction), "")) == []


# ----------------------------------------------------------------------------- editing


def edit_ctx(*, user_id: int = 33, manage: bool = False) -> StubContext:
    """A slash ``/editevent`` context: the person, their permissions, and a modal recorder."""
    return slash(cancel_ctx(user_id=user_id, manage=manage))


def submit_edit(
    cog: Events | None,
    *,
    event_id: int = 1,
    version: int = 0,
    title: str = "Game night",
    when: str = "3d",
    zone: str | None = "",
    description: str | None = "Bring snacks",
    lead: str = "1h",
    role: str = "keep",
    interaction: EventInteraction | None = None,
) -> EventInteraction:
    interaction = interaction or EventInteraction(cog, user_id=33)

    async def go() -> None:
        modal = EditModal(make_event(id=event_id, version=version), role=role)
        modal.name_input._value = title
        modal.when_input._value = when
        modal.zone_input._value = zone
        modal.description_input._value = description
        modal.lead_input._value = lead
        await modal.on_submit(as_interaction(interaction))

    run(go())
    return interaction


@pytest.mark.parametrize(
    ("seconds", "shown"),
    [
        (0, "0s"),
        (30, "30s"),
        (90, "1m 30s"),
        (3600, "1h"),
        (5400, "1h 30m"),
        (86400, "1d"),
        (90061, "1d 1h 1m 1s"),
    ],
)
def test_the_lead_is_shown_in_a_form_that_accepts_it_back(seconds: int, shown: str) -> None:
    assert _format_lead(seconds) == shown


def test_editevent_opens_the_form_prefilled_with_what_is_stored() -> None:
    store = FakeStore()
    store.events[1] = make_event(id=1, message_id=5)
    cog = make(store)
    ctx = edit_ctx()

    command(cog, "editevent", ctx, "1")

    (modal,) = ctx.interaction.modals
    assert isinstance(modal, EditModal)
    assert (modal.event_id, modal.version) == (1, 0)
    assert modal.name_input.value == "Game night"
    assert modal.when_input.value == f"{START:%Y-%m-%d %H:%M}"  # no zone stored: shown in UTC
    assert modal.zone_input.value == "UTC"
    assert modal.description_input.value == "Bring snacks"
    assert modal.lead_input.value == "1h"
    assert ctx.replies == []


def test_the_form_is_prefilled_in_the_events_own_timezone() -> None:
    store = FakeStore()
    store.events[1] = make_event(id=1, zone="Europe/Berlin")
    cog = make(store)
    ctx = edit_ctx()

    command(cog, "editevent", ctx, "1")

    (modal,) = ctx.interaction.modals
    berlin = START.astimezone(ZoneInfo("Europe/Berlin"))
    assert modal.when_input.value == f"{berlin:%Y-%m-%d %H:%M}"  # 13:00, not 12:00 UTC
    assert modal.zone_input.value == "Europe/Berlin"


def test_a_slow_database_answers_busy_instead_of_opening_the_form(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = FakeStore()
    store.events[1] = make_event(id=1)

    async def slow(event_id: int) -> Event | None:
        await asyncio.sleep(0.1)
        return store.events.get(event_id)

    store.get = slow  # type: ignore[method-assign]
    monkeypatch.setattr(events_module, "_PREFILL_SECONDS", 0.01)
    cog = make(store)
    ctx = edit_ctx()

    command(cog, "editevent", ctx, "1")

    assert ctx.interaction.modals == []
    assert text(ctx) == "The database is slow right now. Please try `/editevent` again."


def test_someone_who_may_not_edit_is_refused() -> None:
    store = FakeStore()
    store.events[1] = make_event(id=1, host_id=500)
    cog = make(store)
    ctx = edit_ctx(user_id=77)

    command(cog, "editevent", ctx, "1")

    assert ctx.interaction.modals == []
    assert text(ctx) == "Only the host or someone with Manage Events can edit this event."


def test_someone_with_manage_events_may_edit_anyones_event() -> None:
    store = FakeStore()
    store.events[1] = make_event(id=1, host_id=500)
    cog = make(store)
    ctx = edit_ctx(user_id=77, manage=True)

    command(cog, "editevent", ctx, "1")

    (modal,) = ctx.interaction.modals
    assert isinstance(modal, EditModal)


@pytest.mark.parametrize("status", ["cancelled", "started"])
def test_an_event_that_is_no_longer_open_cannot_be_edited(status: str) -> None:
    store = FakeStore()
    store.events[1] = make_event(id=1, status=status)
    cog = make(store)
    ctx = edit_ctx(manage=True)

    command(cog, "editevent", ctx, "1")

    assert ctx.interaction.modals == []
    assert text(ctx) == "That event has already started or been cancelled, so it cannot be edited."


@pytest.mark.parametrize("value", ["abc", "", "99", "404", "٣", "1" * 19])
def test_an_unknown_foreign_or_malformed_id_cannot_be_edited(value: str) -> None:
    store = FakeStore()
    store.events[99] = make_event(id=99, guild_id=99)  # there, but in another server
    cog = make(store)
    ctx = edit_ctx(manage=True)

    command(cog, "editevent", ctx, value)

    assert text(ctx) == "I can't find an open event like that here."
    assert ctx.interaction.modals == []


def test_an_id_of_eighteen_digits_is_still_accepted() -> None:
    big = 10**17  # eighteen digits: the longest an id can be
    store = FakeStore()
    store.events[big] = make_event(id=big)
    cog = make(store)
    ctx = edit_ctx()

    command(cog, "editevent", ctx, str(big))

    (modal,) = ctx.interaction.modals
    assert isinstance(modal, EditModal) and modal.event_id == big


def test_a_message_invocation_of_editevent_is_told_to_use_the_slash_command() -> None:
    cog = make(FakeStore())
    ctx = cancel_ctx()  # a message context: no interaction to show a modal in

    command(cog, "editevent", ctx, "1")

    assert text(ctx) == "Use the slash command `/editevent` to edit an event."


def test_an_edit_stores_what_the_form_carries_and_redraws_the_card(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = FakeStore()
    store.events[1] = make_event(id=1, message_id=5)
    store.rsvps[(1, 70)] = Rsvp(70, "going", 0, "")  # answered, but nothing moved: no notice
    cog = make(store)
    use(cog, monkeypatch)
    channel = FakeChannel()
    cast("Any", cog.bot).channels[22] = channel

    interaction = submit_edit(
        cog,
        title="  Movie   night ",
        zone="Europe/Berlin",
        description=" Bring snacks ",
        lead="90m",
    )

    (event_id, version, changes, reschedule) = store.edits[0]
    assert (event_id, version, reschedule) == (1, 0, True)  # the lead moved: re-stage the job
    assert changes.title == "Movie night"
    assert changes.description == "Bring snacks"
    assert changes.starts_at == START  # "3d" from now: the start did not move
    assert changes.lead_seconds == 5400
    assert changes.zone == "Europe/Berlin"
    assert store.events[1].version == 1 and store.events[1].title == "Movie night"
    assert channel.sent == []  # nothing moved, so nobody is pinged
    (edit,) = channel.edits
    assert isinstance(edit["embed"], discord.Embed) and edit["view"] is not None
    assert interaction.deferred == [False]
    assert body(interaction) == "Updated **Movie night**."
    assert interaction.sent[0][2]["ephemeral"] is True


def test_a_moved_start_is_announced_to_those_who_answered(monkeypatch: pytest.MonkeyPatch) -> None:
    store = FakeStore()
    store.events[1] = make_event(id=1, message_id=5, version=2)
    store.rsvps[(1, 70)] = Rsvp(70, "going", 0, "")
    store.rsvps[(1, 71)] = Rsvp(71, "maybe", 0, "")
    store.rsvps[(1, 72)] = Rsvp(72, "no", 0, "")
    cog = make(store)
    use(cog, monkeypatch)
    channel = FakeChannel()
    cast("Any", cog.bot).channels[22] = channel

    interaction = submit_edit(cog, version=2, when="4d")

    assert store.edits[0][3] is True  # moved: the job is re-staged
    (content, kwargs) = channel.sent[0]
    new = int((START + timedelta(days=1)).timestamp())
    was = int(START.timestamp())
    assert content == f"**Game night** moved to <t:{new}:F> (was <t:{was}:F>).\n<@70> <@71>"
    allowed = kwargs["allowed_mentions"]
    assert allowed.everyone is False and allowed.roles is False
    assert [u.id for u in allowed.users] == [70, 71]
    assert kwargs["nonce"] == "evedit1.3"  # the version the edit produced
    assert body(interaction) == "Updated **Game night**."


def test_a_huge_move_is_pinged_in_several_messages_and_capped(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    store = FakeStore()
    store.events[1] = make_event(id=1, message_id=5)
    for n in range(450):
        who = 100_000_000_000_000_000 + n
        store.rsvps[(1, who)] = Rsvp(who, "going", 0, "")
    cog = make(store)
    use(cog, monkeypatch)
    channel = FakeChannel()
    cast("Any", cog.bot).channels[22] = channel

    with caplog.at_level(logging.WARNING):
        submit_edit(cog, when="4d")

    assert len(channel.sent) == 5
    assert "Event 1: 450 people were not pinged about the move" in [
        r.getMessage() for r in caplog.records
    ]


def test_an_edit_that_changes_nothing_still_stores_and_keeps_the_job(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = FakeStore()
    store.events[1] = make_event(id=1, message_id=5, zone="UTC")
    cog = make(store)
    use(cog, monkeypatch)
    channel = FakeChannel()
    cast("Any", cog.bot).channels[22] = channel

    interaction = submit_edit(cog, zone="UTC")

    assert store.edits[0][3] is False  # neither the start nor the lead moved
    assert store.events[1].job_id == 5 and store.events[1].version == 1
    assert channel.sent == []
    assert body(interaction) == "Updated **Game night**."


def test_a_move_in_a_channel_that_cannot_hold_messages_is_only_logged(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    store = FakeStore()
    store.events[1] = make_event(id=1, message_id=5)
    store.rsvps[(1, 70)] = Rsvp(70, "going", 0, "")
    cog = make(store)
    use(cog, monkeypatch)
    cast("Any", cog.bot).channels[22] = Named()  # a category, say

    with caplog.at_level(logging.INFO):
        interaction = submit_edit(cog, when="4d")

    assert store.edits and store.events[1].version == 1  # the edit stands
    assert "Event 1: no channel to announce the move in" in [r.getMessage() for r in caplog.records]
    assert body(interaction) == "Updated **Game night**."


def test_a_move_nobody_answered_to_is_not_announced(monkeypatch: pytest.MonkeyPatch) -> None:
    store = FakeStore()
    store.events[1] = make_event(id=1, message_id=5)
    cog = make(store)
    use(cog, monkeypatch)
    channel = FakeChannel()
    cast("Any", cog.bot).channels[22] = channel

    interaction = submit_edit(cog, when="4d")

    assert channel.sent == []
    assert body(interaction) == "Updated **Game night**."


def test_a_move_notice_that_fails_is_logged_and_the_edit_stands(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    store = FakeStore()
    store.events[1] = make_event(id=1, message_id=5)
    store.rsvps[(1, 70)] = Rsvp(70, "going", 0, "")
    cog = make(store)
    use(cog, monkeypatch)
    cast("Any", cog.bot).channels[22] = FakeChannel(fail_send=True)

    with caplog.at_level(logging.INFO):
        interaction = submit_edit(cog, when="4d")

    assert store.edits and store.events[1].version == 1  # the edit itself went through
    assert "Event 1: the channel does not take the move notice" in [
        r.getMessage() for r in caplog.records
    ]
    assert body(interaction) == "Updated **Game night**."


def test_an_edit_is_recorded_in_the_audit_log_with_what_changed(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    store = FakeStore()
    store.events[1] = make_event(id=1, message_id=5)
    cog = make(store)
    use(cog, monkeypatch)
    cast("Any", cog.bot).channels[22] = FakeChannel()

    with caplog.at_level(logging.INFO, logger="aha.audit"):
        submit_edit(cog, title="New title", when="4d", lead="2h")

    (record,) = [r for r in caplog.records if r.name == "aha.audit"]
    extra = cast("Any", record)
    assert record.getMessage() == "Event edited"
    assert (extra.event, extra.changed) == (
        "events.edited",
        ["title", "starts_at", "lead_seconds", "zone"],  # None became "UTC"
    )


def test_an_edit_that_loses_the_race_says_the_event_changed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = FakeStore()
    store.events[1] = make_event(id=1, message_id=5, version=3)
    cog = make(store)
    use(cog, monkeypatch)

    interaction = submit_edit(cog, version=0)

    assert store.edits == []
    assert body(interaction) == (
        "This event changed while you filled in the form. Open `/editevent` again to edit the "
        "current version."
    )


def test_an_empty_optional_field_falls_back_to_the_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = FakeStore()
    store.events[1] = make_event(id=1, message_id=5)
    cog = make(store)
    use(cog, monkeypatch)
    cast("Any", cog.bot).channels[22] = FakeChannel()

    interaction = submit_edit(cog, zone=None, description=None)

    changes = store.edits[0][2]
    assert changes.zone == "UTC" and changes.description == ""
    assert body(interaction) == "Updated **Game night**."


def test_an_event_gone_or_closed_by_submit_time_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = FakeStore()
    store.events[2] = make_event(id=2, guild_id=99)
    store.events[3] = make_event(id=3, status="started")
    cog = make(store)
    use(cog, monkeypatch)

    for event_id, message in (
        (404, "This event does not exist any more."),
        (2, "This event does not exist any more."),
        (3, "That event has already started or been cancelled, so it cannot be edited."),
    ):
        interaction = submit_edit(cog, event_id=event_id)
        assert body(interaction) == message
        assert interaction.sent[0][2]["ephemeral"] is True
    assert store.edits == []


def test_an_edit_without_a_store_or_in_a_dm_says_events_are_off(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cog = make(None, bot_db=False)
    use(cog, monkeypatch)
    interaction = EventInteraction(cog)

    run(
        cog.apply_edit(
            as_interaction(interaction),
            1,
            0,
            title="x",
            when="3d",
            zone="",
            description="",
            lead="1h",
        )
    )

    assert body(interaction) == "Events need a database, which this deployment does not have."

    store = FakeStore()
    cog = make(store)
    dm = EventInteraction(cog)
    dm.guild_id = None
    run(
        cog.apply_edit(
            as_interaction(dm), 1, 0, title="x", when="3d", zone="", description="", lead="1h"
        )
    )
    assert body(dm) == "Events need a database, which this deployment does not have."
    assert store.edits == []


@pytest.mark.parametrize(
    ("form", "message"),
    [
        ({"when": "whenever"}, "I could not read that date"),
        ({"when": "2020-01-01 10:00"}, "The event must start at least a minute from now."),
        ({"zone": "Mars/Base"}, "I don't know that timezone"),
        ({"title": "   "}, "Give the event a title."),
        ({"lead": "soon"}, "`lead` must be a length of time up to 7d, like `30m` or `1d`."),
        ({"lead": "8d"}, "`lead` must be a length of time up to 7d, like `30m` or `1d`."),
    ],
)
def test_a_bad_edit_form_changes_nothing_and_says_why_privately(
    monkeypatch: pytest.MonkeyPatch, form: dict[str, Any], message: str
) -> None:
    store = FakeStore()
    store.events[1] = make_event(id=1, message_id=5)
    cog = make(store)
    use(cog, monkeypatch)

    interaction = submit_edit(cog, **form)

    assert store.edits == []
    assert body(interaction).startswith(message)
    assert interaction.sent[0][2]["ephemeral"] is True


def test_the_edit_form_without_the_cog_says_events_are_off() -> None:
    interaction = submit_edit(None)

    assert body(interaction) == "Events are not available right now."


def edit_autocomplete(
    cog: Events, current: str, *, user_id: int = 33, manage: bool = False
) -> list[Any]:
    interaction = EventInteraction(cog, user_id=user_id)
    cast("Any", interaction.user).guild_permissions = discord.Permissions(manage_events=manage)
    return cast(
        "list[Any]", run(cast("Any", cog).edit_autocomplete(as_interaction(interaction), current))
    )


def test_the_edit_picker_offers_the_events_the_person_may_edit() -> None:
    store = FakeStore()
    store.events[1] = make_event(id=1, title="Mine")
    store.events[2] = make_event(id=2, title="Theirs", host_id=500)
    cog = make(store)

    assert [c.value for c in edit_autocomplete(cog, "")] == ["1"]
    assert [c.value for c in edit_autocomplete(cog, "", manage=True)] == ["1", "2"]
    assert [c.value for c in edit_autocomplete(cog, "THEI", manage=True)] == ["2"]
    assert edit_autocomplete(cog, "zzz", manage=True) == []


def test_the_edit_picker_is_empty_without_a_store_or_outside_a_server() -> None:
    assert edit_autocomplete(make(None, bot_db=False), "") == []
    cog = make(FakeStore())
    interaction = EventInteraction(cog)
    interaction.guild_id = None
    assert run(cast("Any", cog).edit_autocomplete(as_interaction(interaction), "")) == []


# ----------------------------------------------------------------------------- the card message


class FakeChannel(discord.abc.Messageable):
    def __init__(self, fail_fetch: Exception | None = None, *, fail_send: bool = False) -> None:
        self.fail_fetch = fail_fetch
        self.fail_send = fail_send
        self.edits: list[dict[str, Any]] = []
        self.sent: list[tuple[str | None, dict[str, Any]]] = []

    async def _get_channel(self) -> Any:  # pragma: no cover - not used
        return self

    async def send(self, content: str | None = None, **kwargs: Any) -> Any:
        if self.fail_send:
            raise http_error()
        self.sent.append((content, kwargs))
        return None

    async def fetch_message(self, message_id: int) -> Any:
        if self.fail_fetch is not None:
            raise self.fail_fetch

        async def edit(**kwargs: Any) -> None:
            self.edits.append(kwargs)

        return Named(id=message_id, edit=edit)


def test_the_card_is_found_in_the_cache_or_fetched() -> None:
    store = FakeStore()
    event = make_event(id=1, message_id=5)
    store.events[1] = event
    cog = make(store)
    channel = FakeChannel()
    bot = cast("Any", cog.bot)

    bot.channels[22] = channel
    run(cog.refresh_card(event, buttons=True))
    assert len(channel.edits) == 1 and channel.edits[0]["view"] is not None

    class Uncached(dict):  # type: ignore[type-arg]
        pass

    bot.get_channel = lambda channel_id: None  # not cached: fetched instead
    run(cog.refresh_card(event))
    assert len(channel.edits) == 2 and channel.edits[1]["view"] is None


@pytest.mark.parametrize("failure", ["fetch_message", "fetch_channel"])
def test_a_card_that_cannot_be_edited_is_only_logged(
    failure: str, caplog: pytest.LogCaptureFixture
) -> None:
    store = FakeStore()
    event = make_event(id=1, message_id=5)
    store.events[1] = event
    cog = make(store)
    bot = cast("Any", cog.bot)
    if failure == "fetch_message":
        bot.channels[22] = FakeChannel(fail_fetch=http_error())
    else:
        bot.fetch_error = http_error()

    with caplog.at_level(logging.INFO):
        run(cog.refresh_card(event))

    assert "Could not update the card of event 1" in caplog.text


def test_a_card_in_a_channel_that_cannot_hold_messages_is_left_alone() -> None:
    store = FakeStore()
    event = make_event(id=1, message_id=5)
    cog = make(store)
    cast("Any", cog.bot).channels[22] = Named()  # a category, say

    run(cog.refresh_card(event))  # must not raise


def test_there_is_nothing_to_redraw_without_a_message_or_a_store() -> None:
    cog = make(FakeStore())
    run(cog.refresh_card(make_event(message_id=None)))  # no message was ever posted
    run(make(None, bot_db=False).refresh_card(make_event(message_id=5)))


# ----------------------------------------------------------------------------- setup


def test_setup_registers_the_button_and_adds_the_cog() -> None:
    bot = StubBot()
    cast("Any", bot).db = None
    cast("Any", bot).scheduler = None

    run(events_setup(cast("Any", as_bot(bot))))

    assert bot.dynamic_items == [RsvpButton]
    (cog,) = bot.added_cogs
    assert isinstance(cog, Events)


def test_setup_registers_the_job_handler_when_there_is_a_scheduler() -> None:
    registered: list[tuple[str, Any]] = []
    bot = StubBot()
    cast("Any", bot).db = None
    cast("Any", bot).scheduler = Named(
        register=lambda kind, handler: registered.append((kind, handler))
    )

    run(events_setup(cast("Any", as_bot(bot))))

    (cog,) = bot.added_cogs
    assert registered == [("event", cast("Events", cog).deliver)]


def test_the_commands_are_guarded() -> None:
    event = Events.event
    names = {check.__qualname__.split(".")[0] for check in event.checks}
    assert "guild_only" in names and "has_permissions" in names
    assert Events.event.extras["category"] == "Info"
    edit_names = {check.__qualname__.split(".")[0] for check in Events.editevent.checks}
    assert "guild_only" in edit_names
    assert Events.editevent.extras["category"] == "Info"
    assert isinstance(Events.cancelevent.callback, Callable)  # type: ignore[arg-type]


def test_utcnow_is_the_current_time_in_utc() -> None:
    now = events_module.utcnow()

    assert now.tzinfo is not None and now.utcoffset() == timedelta(0)
    assert abs((datetime.now(UTC) - now).total_seconds()) < 5


# ----------------------------------------------------------------------------- role pings (#201)


def role_event_ctx(*roles: Any, **guild_kwargs: Any) -> StubContext:
    """A slash ``/event`` context whose interaction sees the server's ``roles`` (#201)."""
    ctx = slash()
    cast("EventInteraction", ctx.interaction).guild = make_guild(*roles, **guild_kwargs)
    return ctx


def role_edit_ctx(*roles: Any, **guild_kwargs: Any) -> StubContext:
    """A slash ``/editevent`` context whose server carries ``roles`` (#201)."""
    ctx = edit_ctx()
    ctx.guild = make_guild(*roles, **guild_kwargs)
    cast("EventInteraction", ctx.interaction).guild = ctx.guild
    return ctx


def role_interaction(cog: Events | None, *roles: Any, **guild_kwargs: Any) -> EventInteraction:
    """An interaction whose server carries ``roles``; the invoker has no permissions (#201)."""
    interaction = EventInteraction(cog, user_id=33)
    interaction.guild = make_guild(*roles, **guild_kwargs)
    return interaction


def test_a_mentionable_role_travels_into_the_create_modal() -> None:
    cog = make(FakeStore())
    ctx = role_event_ctx(make_role(700))

    command(cog, "event", ctx, "1h", make_role(700))

    (modal,) = ctx.interaction.modals
    assert isinstance(modal, CreateModal)
    assert (modal.role_id, modal.ping_mode) == (700, "attendees")
    assert ctx.replies == []


def test_the_ping_choice_travels_into_the_create_modal() -> None:
    cog = make(FakeStore())
    ctx = role_event_ctx(make_role(700))

    command(cog, "event", ctx, "1h", make_role(700), "both")

    (modal,) = ctx.interaction.modals
    assert (modal.role_id, modal.ping_mode) == (700, "both")


def test_the_create_modal_defaults_to_no_role() -> None:
    modal = CreateModal(DEFAULT_LEAD, "de")
    assert (modal.role_id, modal.ping_mode) == (None, "attendees")


def test_an_unknown_ping_choice_is_refused() -> None:
    cog = make(FakeStore())
    ctx = role_event_ctx()

    command(cog, "event", ctx, "1h", None, "everyone")

    assert ctx.interaction.modals == []
    assert text(ctx) == "The `ping` choice must be `attendees`, `role` or `both`."


def test_the_command_refuses_everyone() -> None:
    cog = make(FakeStore())
    ctx = role_event_ctx()

    command(cog, "event", ctx, "1h", make_role(101, "@everyone", mentionable=False), "role")

    assert ctx.interaction.modals == []
    assert text(ctx) == "@everyone cannot be pinged for an event."


def test_the_command_refuses_managed_roles() -> None:
    cog = make(FakeStore())
    ctx = role_event_ctx(make_role(801, "Bot", managed=True))

    command(cog, "event", ctx, "1h", make_role(801, "Bot", managed=True), "role")

    assert ctx.interaction.modals == []
    assert text(ctx) == "Managed roles cannot be pinged for an event."


def test_the_command_refuses_a_role_from_another_server() -> None:
    cog = make(FakeStore())
    ctx = role_event_ctx()
    foreign = make_role(700)
    foreign.guild = Named(id=99)

    command(cog, "event", ctx, "1h", foreign, "role")

    assert ctx.interaction.modals == []
    assert text(ctx) == "That role is not in this server."


def test_a_quiet_role_needs_the_invokers_permission() -> None:
    cog = make(FakeStore())
    ctx = role_event_ctx(make_role(802, "Quiet", mentionable=False))

    command(cog, "event", ctx, "1h", make_role(802, "Quiet", mentionable=False), "role")

    assert ctx.interaction.modals == []
    assert text(ctx) == "<@&802> is not mentionable, and you cannot mention it here either."


def test_a_quiet_role_the_invoker_may_ping_still_needs_the_bots_permission() -> None:
    cog = make(FakeStore())
    ctx = role_event_ctx(make_role(802, "Quiet", mentionable=False), me=Named())
    quiet = make_role(802, "Quiet", mentionable=False)
    invoker = cast("EventInteraction", ctx.interaction)
    invoker.permissions = discord.Permissions(mention_everyone=True)

    command(cog, "event", ctx, "1h", quiet, "role")

    assert ctx.interaction.modals == []
    assert text(ctx) == (
        "Aha may not Mention Everyone in this channel, so <@&802> would not notify: "
        "make the role mentionable or grant Aha Mention Everyone here."
    )


def test_a_quiet_role_with_the_bots_permission_is_allowed() -> None:
    cog = make(FakeStore())
    ctx = role_event_ctx(make_role(802, "Quiet", mentionable=False), me=Named())
    quiet = make_role(802, "Quiet", mentionable=False)
    invoker = cast("EventInteraction", ctx.interaction)
    invoker.permissions = discord.Permissions(mention_everyone=True)
    invoker.channel = RoleChannel(discord.Permissions(mention_everyone=True))

    command(cog, "event", ctx, "1h", quiet, "role")

    (modal,) = ctx.interaction.modals
    assert (modal.role_id, modal.ping_mode) == (802, "role")


def test_a_quiet_role_in_a_plain_channel_is_refused_without_asking_permissions() -> None:
    cog = make(FakeStore())
    ctx = role_event_ctx(make_role(802, "Quiet", mentionable=False), me=Named())
    invoker = cast("EventInteraction", ctx.interaction)
    invoker.permissions = discord.Permissions(mention_everyone=True)
    invoker.channel = Named(id=22)  # a channel type #201 does not know: refused without asking

    command(cog, "event", ctx, "1h", make_role(802, "Quiet", mentionable=False), "role")

    assert ctx.interaction.modals == []
    assert text(ctx) == (
        "Aha may not Mention Everyone in this channel, so <@&802> would not notify: "
        "make the role mentionable or grant Aha Mention Everyone here."
    )


def test_the_card_shows_whom_it_pings() -> None:
    summary = Summary([], [], [])

    card = render(make_event(ping_role_id=700, ping_mode="role"), summary)
    assert fields_of(card)["Pings"] == "<@&700>"
    (pings,) = [field for field in card.fields if field.name == "Pings"]
    assert pings.inline is True  # side by side with the host, not alone on its line

    card = render(make_event(ping_role_id=700, ping_mode="both"), summary)
    assert fields_of(card)["Pings"] == "<@&700> + people who answered"

    card = render(make_event(ping_role_id=700, ping_mode="both"), summary, "de")
    assert fields_of(card)["Pingt"] == "<@&700> + die Angemeldeten"

    assert "Pings" not in fields_of(render(make_event(ping_mode="role"), summary))
    assert "Pings" not in fields_of(
        render(make_event(ping_role_id=700, ping_mode="attendees"), summary)
    )


def test_the_card_lists_pings_after_the_host() -> None:
    card = render(make_event(ping_role_id=700, ping_mode="role"), Summary([], [], []))

    assert [field.name for field in card.fields][:3] == ["When", "Host", "Pings"]


def test_creating_with_a_role_pings_it_on_the_card(monkeypatch: pytest.MonkeyPatch) -> None:
    store = FakeStore()
    cog = make(store)
    use(cog, monkeypatch)
    interaction = role_interaction(cog, make_role(700))

    submit_create(cog, role_id=700, ping_mode="role", interaction=interaction)

    (created,) = store.created
    assert (created["ping_role_id"], created["ping_mode"]) == (700, "role")
    kind, content, kwargs = interaction.sent[0]
    assert kind == "response" and content == "<@&700>"
    allowed = kwargs["allowed_mentions"]
    assert allowed.everyone is False and allowed.users is False
    assert [role.id for role in allowed.roles] == [700]
    assert kwargs["embed"].title == "Game night"
    assert [item.custom_id for item in kwargs["view"].children] == [
        "aha:rsvp:going:1",
        "aha:rsvp:maybe:1",
        "aha:rsvp:no:1",
    ]
    assert (store.events[1].ping_role_id, store.events[1].ping_mode) == (700, "role")


def test_creating_with_both_pings_the_role_on_the_card(monkeypatch: pytest.MonkeyPatch) -> None:
    store = FakeStore()
    cog = make(store)
    use(cog, monkeypatch)
    interaction = role_interaction(cog, make_role(700))

    submit_create(cog, role_id=700, ping_mode="both", interaction=interaction)

    ((_, content, kwargs),) = interaction.sent
    assert content == "<@&700>"
    assert [role.id for role in kwargs["allowed_mentions"].roles] == [700]
    assert store.events[1].ping_mode == "both"


def test_attendees_mode_keeps_the_role_without_pinging_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = FakeStore()
    cog = make(store)
    use(cog, monkeypatch)
    interaction = role_interaction(cog, make_role(700))

    submit_create(cog, role_id=700, interaction=interaction)

    assert (store.created[0]["ping_role_id"], store.created[0]["ping_mode"]) == (700, "attendees")
    _, _, kwargs = interaction.sent[0]
    assert_no_pings(kwargs["allowed_mentions"])


def test_a_mode_that_pings_a_role_without_one_falls_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = FakeStore()
    cog = make(store)
    use(cog, monkeypatch)
    interaction = role_interaction(cog)

    submit_create(cog, ping_mode="role", interaction=interaction)

    assert (store.created[0]["ping_role_id"], store.created[0]["ping_mode"]) == (None, "attendees")
    _, _, kwargs = interaction.sent[0]
    assert_no_pings(kwargs["allowed_mentions"])


def test_an_unknown_ping_mode_falls_back_to_attendees(monkeypatch: pytest.MonkeyPatch) -> None:
    store = FakeStore()
    cog = make(store)
    use(cog, monkeypatch)
    interaction = role_interaction(cog, make_role(700))

    submit_create(cog, role_id=700, ping_mode="everyone", interaction=interaction)

    assert store.created[0]["ping_mode"] == "attendees"
    assert store.events[1].ping_role_id == 700  # the role itself stands


def test_a_role_that_vanished_before_submit_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    store = FakeStore()
    cog = make(store)
    use(cog, monkeypatch)
    interaction = role_interaction(cog, make_role(700))

    submit_create(cog, role_id=999, ping_mode="role", interaction=interaction)

    assert store.created == [] and store.events == {}
    assert body(interaction) == "That role is not in this server."
    assert interaction.sent[0][2]["ephemeral"] is True


def test_a_stale_modal_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    store = FakeStore()
    cog = make(store)
    use(cog, monkeypatch)
    role = make_role(700)
    interaction = role_interaction(cog, role)
    role.mentionable = False  # turned quiet while the form was open

    submit_create(cog, role_id=700, ping_mode="role", interaction=interaction)

    assert store.created == []
    assert body(interaction) == "<@&700> is not mentionable, and you cannot mention it here either."
    assert interaction.sent[0][2]["ephemeral"] is True


def test_creating_with_a_role_but_no_cached_server_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = FakeStore()
    cog = make(store)
    use(cog, monkeypatch)
    interaction = role_interaction(cog, make_role(700))
    interaction.guild = None  # the cache lost the server; the id still says server 11

    submit_create(cog, role_id=700, ping_mode="role", interaction=interaction)

    assert store.created == []
    assert body(interaction) == "That role is not in this server."


def test_a_create_refusal_is_written_in_the_invokers_language(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = FakeStore()
    cog = make(store)
    use(cog, monkeypatch)
    interaction = role_interaction(cog)
    interaction.locale = discord.Locale.german

    submit_create(cog, role_id=999, ping_mode="role", interaction=interaction)

    assert store.created == []
    assert body(interaction) == "Diese Rolle gibt es in diesem Server nicht."


def test_editevent_carries_the_role_change_into_the_form() -> None:
    store = FakeStore()
    store.events[1] = make_event(id=1)
    cog = make(store)

    for typed, carried in (("700", "700"), ("keep", "keep"), ("", "keep"), ("clear", "clear")):
        ctx = role_edit_ctx(make_role(700))

        command(cog, "editevent", ctx, "1", typed)

        (modal,) = ctx.interaction.modals
        assert isinstance(modal, EditModal) and modal.role == carried


@pytest.mark.parametrize(
    ("typed", "refusal"),
    [
        ("999", "That role is not in this server."),
        ("Veterans", "That role is not in this server."),
        ("1" * 20, "That role is not in this server."),
        ("801", "Managed roles cannot be pinged for an event."),
        ("101", "@everyone cannot be pinged for an event."),
        ("802", "<@&802> is not mentionable, and you cannot mention it here either."),
    ],
)
def test_editevent_refuses_a_role_it_cannot_ping(typed: str, refusal: str) -> None:
    store = FakeStore()
    store.events[1] = make_event(id=1)
    cog = make(store)
    ctx = role_edit_ctx(
        make_role(700),
        make_role(801, "Bot", managed=True),
        make_role(802, "Quiet", mentionable=False),
    )

    command(cog, "editevent", ctx, "1", typed)

    assert ctx.interaction.modals == []
    assert text(ctx) == refusal


def test_editevent_needs_the_bots_permission_for_a_quiet_role() -> None:
    store = FakeStore()
    store.events[1] = make_event(id=1)
    cog = make(store)
    ctx = role_edit_ctx(make_role(802, "Quiet", mentionable=False), me=Named())
    invoker = cast("EventInteraction", ctx.interaction)
    invoker.permissions = discord.Permissions(mention_everyone=True)

    command(cog, "editevent", ctx, "1", "802")

    assert ctx.interaction.modals == []
    assert text(ctx) == (
        "Aha may not Mention Everyone in this channel, so <@&802> would not notify: "
        "make the role mentionable or grant Aha Mention Everyone here."
    )


def test_an_edit_can_change_the_role(monkeypatch: pytest.MonkeyPatch) -> None:
    store = FakeStore()
    store.events[1] = make_event(id=1, ping_role_id=700, ping_mode="both")
    cog = make(store)
    use(cog, monkeypatch)
    interaction = role_interaction(cog, make_role(800))

    submit_edit(cog, role="800", interaction=interaction)

    (_, _, changes, reschedule) = store.edits[0]
    assert (changes.ping_role_id, changes.ping_mode) == (800, "both")  # the mode stands
    assert reschedule is False
    assert (store.events[1].ping_role_id, store.events[1].ping_mode) == (800, "both")


def test_an_edit_can_clear_the_role(monkeypatch: pytest.MonkeyPatch) -> None:
    store = FakeStore()
    store.events[1] = make_event(id=1, ping_role_id=700, ping_mode="both")
    cog = make(store)
    use(cog, monkeypatch)
    interaction = role_interaction(cog)

    submit_edit(cog, role="clear", interaction=interaction)

    changes = store.edits[0][2]
    assert (changes.ping_role_id, changes.ping_mode) == (None, "attendees")


def test_an_edit_keeps_the_role_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    store = FakeStore()
    store.events[1] = make_event(id=1, ping_role_id=700, ping_mode="role")
    cog = make(store)
    use(cog, monkeypatch)
    interaction = role_interaction(cog, make_role(800))

    submit_edit(cog, interaction=interaction)

    changes = store.edits[0][2]
    assert (changes.ping_role_id, changes.ping_mode) == (700, "role")


@pytest.mark.parametrize(
    ("typed", "refusal"),
    [
        ("999", "That role is not in this server."),
        ("abc", "That role is not in this server."),
        ("801", "Managed roles cannot be pinged for an event."),
        ("802", "<@&802> is not mentionable, and you cannot mention it here either."),
    ],
)
def test_an_edit_refuses_a_role_it_cannot_ping(
    typed: str, refusal: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = FakeStore()
    store.events[1] = make_event(id=1, ping_role_id=700, ping_mode="role")
    cog = make(store)
    use(cog, monkeypatch)
    interaction = role_interaction(
        cog,
        make_role(700),
        make_role(801, "Bot", managed=True),
        make_role(802, "Quiet", mentionable=False),
    )

    submit_edit(cog, role=typed, interaction=interaction)

    assert store.edits == []
    assert body(interaction) == refusal
    assert interaction.sent[0][2]["ephemeral"] is True


@pytest.mark.parametrize(
    ("typed", "refusal"),
    [
        ("999", "Diese Rolle gibt es in diesem Server nicht."),
        ("801", "Verwaltete Rollen können für ein Event nicht gepingt werden."),
    ],
)
def test_an_edit_refusal_is_written_in_the_events_language(
    typed: str, refusal: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = FakeStore()
    store.events[1] = make_event(id=1, ping_role_id=700, ping_mode="role")
    cog = make(store)
    use(cog, monkeypatch)
    interaction = role_interaction(cog, make_role(700), make_role(801, "Bot", managed=True))
    interaction.locale = discord.Locale.german

    submit_edit(cog, role=typed, interaction=interaction)

    assert store.edits == []
    assert body(interaction) == refusal


def test_the_role_picker_offers_keep_clear_and_the_servers_roles() -> None:
    cog = make(FakeStore())
    interaction = EventInteraction(cog)
    interaction.guild = make_guild(make_role(700), make_role(801, "Bot", managed=True))

    choices = run(cast("Any", cog).edit_role_autocomplete(as_interaction(interaction), ""))

    assert [(c.name, c.value) for c in choices] == [
        ("Keep the current role", "keep"),
        ("Clear the role", "clear"),
        ("Veterans", "700"),
    ]


def test_the_role_picker_filters_by_name() -> None:
    cog = make(FakeStore())
    interaction = EventInteraction(cog)
    interaction.guild = make_guild(make_role(700, "Veterans"), make_role(701, "Mods"))

    picker = cast("Any", cog).edit_role_autocomplete
    vetted = run(picker(as_interaction(interaction), "vet"))
    assert [c.value for c in vetted] == ["700"]
    assert [c.value for c in run(picker(as_interaction(interaction), "clear"))] == ["clear"]


def test_the_role_picker_stays_within_discords_limit() -> None:
    cog = make(FakeStore())
    interaction = EventInteraction(cog)
    interaction.guild = make_guild(*[make_role(700 + n, f"Role{n}") for n in range(30)])

    choices = run(cast("Any", cog).edit_role_autocomplete(as_interaction(interaction), "role"))

    assert len(choices) == 25
    assert [c.value for c in choices[:2]] == ["keep", "clear"]


def test_the_role_picker_is_empty_outside_a_server() -> None:
    cog = make(FakeStore())
    interaction = EventInteraction(cog)
    interaction.guild = None

    assert run(cast("Any", cog).edit_role_autocomplete(as_interaction(interaction), "")) == []
