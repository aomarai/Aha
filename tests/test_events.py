"""Offline tests for ``/event`` and its buttons and modals, with an in-memory event store."""

from __future__ import annotations

import asyncio
import inspect
import logging
import re
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any, cast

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
    Events,
    GoingModal,
    RsvpButton,
    render,
    rsvp_view,
)
from aha.cogs.events import setup as events_setup
from aha.eventstore import Event, EventLimitError, EventStore, Rsvp, Summary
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
        "job_id": 5,
    }
    values.update(changes)
    return Event(**values)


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
        fetch_error=None,
    )
    bot.get_channel = lambda channel_id: bot.channels.get(channel_id)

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
    ctx = slash()
    command(cog, "cancelevent", ctx, "1")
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
    interaction: EventInteraction | None = None,
) -> EventInteraction:
    interaction = interaction or EventInteraction(cog, user_id=33)

    async def go() -> None:
        modal = CreateModal(lead)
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


def test_both_modals_fit_discords_limits() -> None:
    async def go() -> None:
        for modal in (CreateModal(DEFAULT_LEAD), GoingModal(1), CreateModal(DEFAULT_LEAD, "de")):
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
    for name in ("events", "myevents", "cancelevent"):
        ctx = StubContext(guild=False)
        command(cog, name, ctx, *(("1",) if name == "cancelevent" else ()))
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


# ----------------------------------------------------------------------------- the card message


class FakeChannel(discord.abc.Messageable):
    def __init__(self, fail_fetch: Exception | None = None) -> None:
        self.fail_fetch = fail_fetch
        self.edits: list[dict[str, Any]] = []

    async def _get_channel(self) -> Any:  # pragma: no cover - not used
        return self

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
    assert isinstance(Events.cancelevent.callback, Callable)  # type: ignore[arg-type]


def test_utcnow_is_the_current_time_in_utc() -> None:
    now = events_module.utcnow()

    assert now.tzinfo is not None and now.utcoffset() == timedelta(0)
    assert abs((datetime.now(UTC) - now).total_seconds()) < 5
