"""Exact-behaviour tests for the event cog: wording per language, privacy flags and limits.

``test_events.py`` proves the flows; these pin down the details a flow test would not notice if
they changed: every reply is private, every text follows the person's language, a form field keeps
its limits, and a long list is cut at exactly the right place.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from typing import Any, cast

import discord
import pytest

from aha.cogs.events import (
    DEFAULT_LEAD,
    DESCRIPTION_LIMIT,
    NOTE_LIMIT,
    TITLE_LIMIT,
    CreateModal,
    Events,
    GoingModal,
    RsvpButton,
    _people,
    _person,
    render,
    rsvp_view,
)
from aha.eventstore import EventStore, Rsvp, Summary
from aha.eventtime import WhenError, parse_when, resolve_zone
from aha.i18n import t
from tests.helpers import Named, StubContext, StubInteraction, as_interaction, http_error
from tests.test_events import (
    NOW,
    START,
    EventInteraction,
    FakeStore,
    command,
    fields_of,
    make,
    make_event,
    replace_event,
    run,
    text,
    use,
)

GERMAN = discord.Locale.german


def german(interaction: StubInteraction) -> None:
    interaction.locale = GERMAN


def sent_private(interaction: StubInteraction, index: int = 0) -> bool:
    return interaction.sent[index][2].get("ephemeral") is True


def error_text(interaction: StubInteraction, index: int = 0) -> str:
    return cast("str", interaction.sent[index][2]["embed"].description)


# ----------------------------------------------------------------------------- time parsing


def test_the_error_carries_its_key_as_the_message() -> None:
    assert str(WhenError("events.when_past")) == "events.when_past"
    zone = resolve_zone("Europe/Berlin")
    start = parse_when("2026-12-05 19:30", zone, NOW)
    assert start.tzinfo is UTC  # an absolute time is converted to UTC, not left in the local zone


# ----------------------------------------------------------------------------- the card


def test_a_note_is_cut_at_forty_characters() -> None:
    note = "x" * 41

    line = _person(Rsvp(7, "going", 0, note))

    assert line == f"<@7> · {'x' * 39}…"
    assert _person(Rsvp(7, "going", 0, "x" * 40)) == f"<@7> · {'x' * 40}"


def _lines(count: int, note: str = "") -> list[Rsvp]:
    return [Rsvp(100_000_000_000_000_000 + n, "going", 0, note) for n in range(count)]


def _reference(answers: list[Rsvp], locale: str) -> str:
    """The longest list that fits a field, found the slow way."""
    lines = [_person(a) for a in answers]
    for shown in range(len(lines), -1, -1):
        parts = lines[:shown]
        if shown < len(lines):
            parts = [*parts, t("events.more", locale, count=len(lines) - shown)]
        candidate = "\n".join(parts)
        if len(candidate) <= 1000:
            return candidate
    raise AssertionError("not even the marker fits")


@pytest.mark.parametrize("locale", ["en-US", "de"])
@pytest.mark.parametrize("note", ["", "a note", "n" * 60])
def test_a_long_list_shows_as_many_people_as_fit_for_every_length(locale: str, note: str) -> None:
    for count in range(0, 120):
        answers = _lines(count, note)
        shown = _people(answers, locale)
        assert shown == (_reference(answers, locale) if count else t("events.nobody", locale))
        assert len(shown) <= 1000


def test_a_list_of_exactly_the_limit_is_shown_whole_and_one_more_character_is_not() -> None:
    def build(last_note: int) -> list[Rsvp]:
        answers = _lines(40)  # 40 mentions of 21 characters and 39 line breaks: 879
        for index, size in enumerate((40, 40, last_note)):  # notes add 3 + their length each
            answers[index] = Rsvp(answers[index].user_id, "going", 0, "n" * size)
        return answers

    exact, over = build(32), build(33)

    assert len("\n".join(_person(a) for a in exact)) == 1000
    assert "more" not in _people(exact, "en-US")
    assert len("\n".join(_person(a) for a in over)) == 1001
    assert "more" in _people(over, "en-US")
    assert len(_people(over, "en-US")) <= 1000


def test_nobody_is_said_in_the_readers_language() -> None:
    assert _people([], "de") == t("events.nobody", "de")
    assert _people([], "de") != t("events.nobody", "en-US")


def test_the_card_has_the_expected_layout_in_both_languages() -> None:
    for locale in ("en-US", "de"):
        card = render(
            make_event(), Summary([Rsvp(1, "going", 2, "")], [Rsvp(2, "maybe", 0, "")], []), locale
        )

        layout = [(f.name, f.inline) for f in card.fields]
        assert layout == [
            (t("events.card_when", locale), False),
            (t("events.card_host", locale), True),
            (t("events.card_going", locale, count=3), True),
            (t("events.card_maybe", locale, count=1), True),
            (t("events.card_no", locale, count=0), True),
        ]
        assert [f.value for f in card.fields][-1] == t("events.nobody", locale)


@pytest.mark.parametrize("status", ["cancelled", "started"])
def test_a_closed_card_says_so_in_the_events_language(status: str) -> None:
    card = render(make_event(status=status), Summary([], [], []), "de")

    assert (card.description or "").startswith(f"**{t(f'events.card_{status}', 'de')}**")


def test_a_cancelled_listed_person_is_still_counted_from_the_stored_answers() -> None:
    no = [Rsvp(5, "no", 0, "")]

    card = render(make_event(), Summary([], [], no))

    assert fields_of(card)["Can't go (1)"] == "<@5>"


def test_long_titles_and_descriptions_are_cut_to_discords_limits() -> None:
    event = make_event(title="t" * 300, description="d" * 3000)

    card = render(event, Summary([], [], []))

    assert len(card.title or "") == TITLE_LIMIT and (card.title or "").endswith("…")
    assert len(card.description or "") == DESCRIPTION_LIMIT


# ----------------------------------------------------------------------------- buttons


@pytest.mark.parametrize(
    ("answer", "style"),
    [
        ("going", discord.ButtonStyle.success),
        ("maybe", discord.ButtonStyle.secondary),
        ("no", discord.ButtonStyle.danger),
    ],
)
@pytest.mark.parametrize("locale", ["en-US", "de"])
def test_each_button_has_its_label_style_and_id(
    answer: str, style: discord.ButtonStyle, locale: str
) -> None:
    button = RsvpButton(answer, 41, locale)

    assert button.item.label == t(f"events.button_{answer}", locale)
    assert button.item.style is style
    assert button.item.custom_id == f"aha:rsvp:{answer}:41"
    assert (button.answer, button.event_id) == (answer, 41)


def test_the_view_has_the_three_buttons_in_the_locale_and_never_times_out() -> None:
    async def go() -> None:
        view = rsvp_view(41, "de")
        assert view.timeout is None
        labels = [cast("Any", item).item.label for item in view.children]
        assert labels == [t(f"events.button_{a}", "de") for a in ("going", "maybe", "no")]

    run(go())


def test_going_opens_a_modal_in_the_clickers_language() -> None:
    interaction = EventInteraction(None)
    german(interaction)

    run(RsvpButton("going", 41).callback(as_interaction(interaction)))

    (modal,) = interaction.modals
    assert modal.title == t("events.going_title", "de")


def test_a_click_without_the_cog_is_answered_privately_in_the_clickers_language() -> None:
    interaction = EventInteraction(None)
    german(interaction)

    run(RsvpButton("no", 41).callback(as_interaction(interaction)))

    assert error_text(interaction) == t("events.off", "de")
    assert sent_private(interaction)


# ----------------------------------------------------------------------------- the modals


def box(
    modal: discord.ui.Modal, index: int
) -> tuple[discord.ui.Label[Any], discord.ui.TextInput[Any]]:
    label = cast("discord.ui.Label[Any]", modal.children[index])
    return label, cast("discord.ui.TextInput[Any]", label.component)


@pytest.mark.parametrize("locale", ["en-US", "de"])
def test_the_create_form_has_its_fields_with_their_limits(locale: str) -> None:
    async def go() -> None:
        modal = CreateModal(timedelta(minutes=30), locale)
        assert modal.title == t("events.create_title", locale)
        assert modal.timeout == 600
        assert modal.lead == timedelta(minutes=30)
        expected = [
            ("events.field_title", 100, True, "", discord.TextStyle.short, None),
            ("events.field_when", 40, True, "", discord.TextStyle.short, "events.when_placeholder"),
            ("events.field_zone", 40, False, "UTC", discord.TextStyle.short, None),
            ("events.field_description", 1000, False, "", discord.TextStyle.paragraph, None),
        ]
        assert len(modal.children) == 4
        for index, (key, limit, required, default, style, placeholder) in enumerate(expected):
            label, field = box(modal, index)
            assert label.text == t(key, locale)
            assert (field.max_length, field.required, field.style) == (limit, required, style)
            assert (field.default or "") == default
            assert field.placeholder == (t(placeholder, locale) if placeholder else None)
        assert (
            modal.name_input,
            modal.when_input,
            modal.zone_input,
            modal.description_input,
        ) == tuple(box(modal, i)[1] for i in range(4))

    run(go())


@pytest.mark.parametrize("locale", ["en-US", "de"])
def test_the_going_form_has_its_fields_with_their_limits(locale: str) -> None:
    async def go() -> None:
        modal = GoingModal(41, locale)
        assert modal.title == t("events.going_title", locale)
        assert modal.timeout == 300
        assert modal.event_id == 41
        guests_label, guests = box(modal, 0)
        note_label, note = box(modal, 1)
        assert guests_label.text == t("events.guests_label", locale, limit=9)
        assert (guests.default, guests.max_length, guests.required) == ("0", 2, False)
        assert guests.style is discord.TextStyle.short
        assert note_label.text == t("events.note_label", locale)
        assert (note.max_length, note.required, note.style) == (
            NOTE_LIMIT,
            False,
            discord.TextStyle.paragraph,
        )
        assert (modal.guests_input, modal.note_input) == (guests, note)

    run(go())


def test_a_refused_guest_count_is_explained_privately_in_the_language() -> None:
    interaction = EventInteraction(make(FakeStore()))
    german(interaction)

    async def go() -> None:
        modal = GoingModal(41)
        modal.guests_input._value = "12"
        modal.note_input._value = ""
        await modal.on_submit(as_interaction(interaction))

    run(go())

    assert error_text(interaction) == t("events.guests_invalid", "de", limit=9)
    assert sent_private(interaction)


def test_going_without_the_cog_answers_privately_in_the_language() -> None:
    interaction = EventInteraction(None)
    german(interaction)

    async def go() -> None:
        modal = GoingModal(41)
        modal.guests_input._value = "1"
        await modal.on_submit(as_interaction(interaction))

    run(go())

    assert error_text(interaction) == t("events.off", "de")
    assert sent_private(interaction)


def test_a_failing_modal_logs_what_failed_and_apologises_privately(
    caplog: pytest.LogCaptureFixture,
) -> None:
    async def boom(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("x")

    cog = make(FakeStore())
    cog.answer = boom  # type: ignore[method-assign]
    interaction = EventInteraction(cog)
    german(interaction)

    async def go() -> None:
        modal = GoingModal(41)
        modal.guests_input._value = "1"
        await modal.on_submit(as_interaction(interaction))

    with caplog.at_level(logging.WARNING):
        run(go())

    assert error_text(interaction) == t("events.failed", "de")
    assert sent_private(interaction)
    assert "Answering Going failed" in [r.getMessage() for r in caplog.records]


def test_failing_to_apologise_says_what_could_not_be_said(caplog: pytest.LogCaptureFixture) -> None:
    async def boom(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("x")

    cog = make(FakeStore())
    cog.answer = boom  # type: ignore[method-assign]
    interaction = EventInteraction(cog)
    interaction.fail_send = True

    async def go() -> None:
        modal = GoingModal(41)
        modal.guests_input._value = "1"
        await modal.on_submit(as_interaction(interaction))

    with caplog.at_level(logging.WARNING):
        run(go())

    assert "Could not tell the user that Answering Going failed" in [
        r.getMessage() for r in caplog.records
    ]


# ----------------------------------------------------------------------------- the cog itself


def test_the_cog_builds_its_store_from_the_bots_database_unless_given_one() -> None:
    database = Named()
    bot = cast("Any", Named(db=database))

    built = Events(bot)
    assert isinstance(built._store, EventStore)
    assert cast("Any", built._store)._db is database
    assert Events(cast("Any", Named(db=None)))._store is None
    given = FakeStore()
    assert cast("Any", Events(bot, cast("Any", given))._store) is given
    assert cast("Any", Events(cast("Any", Named(db=None)), cast("Any", given))._store) is given


def test_every_command_without_a_database_answers_privately_in_the_language() -> None:
    for name in ("event", "events", "myevents", "cancelevent", "editevent"):
        cog = make(None, bot_db=False)
        ctx = StubContext()
        ctx.interaction = EventInteraction(None)
        german(ctx.interaction)
        args = (
            ("1h",) if name == "event" else ("1",) if name in ("cancelevent", "editevent") else ()
        )

        command(cog, name, ctx, *args)

        (reply,) = ctx.replies
        assert reply[1]["embed"].description == t("events.unavailable", "de")
        assert reply[1]["ephemeral"] is True


# ----------------------------------------------------------------------------- creating


def create_directly(
    cog: Events,
    interaction: EventInteraction,
    **form: Any,
) -> None:
    values: dict[str, Any] = {
        "title": "Game night",
        "when": "3d",
        "zone": "UTC",
        "description": "",
        "lead": DEFAULT_LEAD,
    }
    values.update(form)
    run(cog.create(as_interaction(interaction), **values))


def test_every_refusal_is_private_and_in_the_language(monkeypatch: pytest.MonkeyPatch) -> None:
    store = FakeStore()
    cog = make(store)
    use(cog, monkeypatch)
    cases = [
        ({"when": "whenever"}, t("events.when_invalid", "de")),
        ({"zone": "Mars/Base"}, t("events.tz_invalid", "de")),
        ({"title": ""}, t("events.title_empty", "de")),
    ]
    for kwargs, expected in cases:
        interaction = EventInteraction(cog)
        german(interaction)
        create_directly(cog, interaction, **kwargs)
        assert error_text(interaction) == expected
        assert sent_private(interaction)


def test_no_store_or_no_guild_is_refused_privately_in_the_language(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for cog_store, in_guild in ((None, True), (FakeStore(), False)):
        cog = make(cog_store, bot_db=cog_store is not None)
        interaction = EventInteraction(cog)
        german(interaction)
        if not in_guild:
            interaction.guild_id = None
        create_directly(cog, interaction)
        assert error_text(interaction) == t("events.unavailable", "de")
        assert sent_private(interaction)
    cog = make(FakeStore())
    interaction = EventInteraction(cog)
    interaction.channel_id = None  # type: ignore[assignment]
    create_directly(cog, interaction)
    assert error_text(interaction) == t("events.unavailable", "en-US")


@pytest.mark.parametrize(
    ("scope", "key"), [("guild", "events.limit_guild"), ("host", "events.limit_host")]
)
def test_a_full_server_or_host_is_told_so_privately_in_the_language(
    monkeypatch: pytest.MonkeyPatch, scope: str, key: str
) -> None:
    from aha.eventstore import EventLimitError

    store = FakeStore()
    store.limit = EventLimitError(scope, 7)
    cog = make(store)
    use(cog, monkeypatch)
    interaction = EventInteraction(cog)
    german(interaction)

    create_directly(cog, interaction)

    assert error_text(interaction) == t(key, "de", limit=7)
    assert sent_private(interaction)


def test_the_stored_event_and_its_card_use_the_hosts_language(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = FakeStore()
    cog = make(store)
    use(cog, monkeypatch)
    interaction = EventInteraction(cog)
    german(interaction)

    create_directly(cog, interaction, description="  Bring snacks \n ")

    (created,) = store.created
    assert created["locale"] == "de"
    assert created["description"] == "Bring snacks"
    kwargs = interaction.sent[0][2]
    assert t("events.card_when", "de") in fields_of(kwargs["embed"])
    labels = [cast("Any", item).item.label for item in kwargs["view"].children]
    assert labels == [t(f"events.button_{a}", "de") for a in ("going", "maybe", "no")]


@pytest.mark.parametrize(
    ("minutes_before_start", "stage"),
    [(61, "start"), (62, "remind"), (60, "start"), (90, "remind")],
)
def test_the_reminder_is_skipped_only_when_it_would_be_less_than_a_minute_away(
    monkeypatch: pytest.MonkeyPatch, minutes_before_start: int, stage: str
) -> None:
    # lead is one hour: the reminder would be (minutes_before_start - 60) minutes from now
    store = FakeStore()
    cog = make(store)
    use(cog, monkeypatch)

    create_directly(cog, EventInteraction(cog), when=f"{minutes_before_start}m")

    assert store.created[0]["payload"] == {"stage": stage}


def test_a_reminder_exactly_a_minute_away_is_skipped_and_one_a_little_later_is_sent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = FakeStore()
    cog = make(store)
    use(cog, monkeypatch)

    create_directly(cog, EventInteraction(cog), when="3660s")  # reminder due in exactly 60 s
    create_directly(cog, EventInteraction(cog), when="3661s")  # 61 s

    assert [c["payload"]["stage"] for c in store.created] == ["start", "remind"]


def test_an_event_that_vanished_is_reported_privately_in_the_language(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = FakeStore()
    store.vanish_after_create = True
    cog = make(store)
    use(cog, monkeypatch)
    interaction = EventInteraction(cog)
    german(interaction)

    create_directly(cog, interaction)  # called directly: an error here would not be hidden

    assert error_text(interaction) == t("events.failed", "de")
    assert sent_private(interaction)


def test_a_card_that_cannot_be_posted_is_logged_with_the_event_id(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    store = FakeStore()
    cog = make(store)
    use(cog, monkeypatch)
    interaction = EventInteraction(cog)
    interaction.fail_send = True

    with caplog.at_level(logging.WARNING):
        create_directly(cog, interaction)

    assert "Could not post the card of event 1; cancelling it" in [
        r.getMessage() for r in caplog.records
    ]


def test_the_form_passes_every_value_to_the_cog(monkeypatch: pytest.MonkeyPatch) -> None:
    store = FakeStore()
    cog = make(store)
    use(cog, monkeypatch)
    interaction = EventInteraction(cog)

    async def go() -> None:
        modal = CreateModal(timedelta(minutes=45))
        modal.name_input._value = "Movie  night"
        modal.when_input._value = "2d"
        modal.zone_input._value = None  # left empty: UTC
        modal.description_input._value = None  # left empty
        await modal.on_submit(as_interaction(interaction))

    run(go())

    (created,) = store.created
    assert created["title"] == "Movie night"
    assert created["description"] == ""
    assert created["lead_seconds"] == 45 * 60
    assert created["starts_at"] == NOW + timedelta(days=2)

    store2 = FakeStore()
    cog2 = make(store2)
    use(cog2, monkeypatch)
    interaction2 = EventInteraction(cog2)

    async def go2() -> None:
        modal = CreateModal(timedelta(minutes=45))
        modal.name_input._value = "x"
        modal.when_input._value = "2026-12-05 19:30"
        modal.zone_input._value = "Europe/Berlin"
        modal.description_input._value = "About it"
        await modal.on_submit(as_interaction(interaction2))

    run(go2())

    assert store2.created[0]["description"] == "About it"
    assert store2.created[0]["starts_at"] == datetime(2026, 12, 5, 18, 30, tzinfo=UTC)


def test_the_form_without_the_cog_answers_privately_in_the_language() -> None:
    interaction = EventInteraction(None)
    german(interaction)

    async def go() -> None:
        modal = CreateModal(DEFAULT_LEAD)
        modal.name_input._value = "x"
        modal.when_input._value = "2d"
        await modal.on_submit(as_interaction(interaction))

    run(go())

    assert error_text(interaction) == t("events.off", "de")
    assert sent_private(interaction)


# ----------------------------------------------------------------------------- answering


def test_answering_replies_in_the_clickers_language_and_the_card_in_the_events() -> None:
    store = FakeStore()
    store.events[41] = make_event(id=41, locale="de", title="T" * 70)
    cog = make(store)
    interaction = EventInteraction(cog, user_id=77)  # the clicker reads English

    run(cog.answer(as_interaction(interaction), 41, "maybe"))

    (edited,) = interaction.edited
    assert t("events.card_when", "de") in fields_of(
        edited["embed"]
    )  # the card: the event's language
    assert store.rsvps[(41, 77)] == Rsvp(77, "maybe", 0, "")  # no guests and no note by default
    expected = t("events.answered_maybe", "en-US", title="T" * 59 + "…")
    assert error_text(interaction) == expected
    assert sent_private(interaction)


def test_the_confirmation_is_in_the_clickers_language() -> None:
    store = FakeStore()
    store.events[41] = make_event(id=41, title="Spieleabend")
    cog = make(store)
    for answer in ("going", "maybe", "no"):
        interaction = EventInteraction(cog, user_id=77)
        german(interaction)

        run(cog.answer(as_interaction(interaction), 41, answer))

        assert error_text(interaction) == t(f"events.answered_{answer}", "de", title="Spieleabend")


@pytest.mark.parametrize(
    ("setup", "key"),
    [("missing", "events.gone"), ("closed", "events.closed"), ("foreign", "events.closed")],
)
def test_refusals_while_answering_are_private_and_in_the_clickers_language(
    setup: str, key: str
) -> None:
    store = FakeStore()
    if setup == "closed":
        store.events[41] = make_event(id=41, status="started")
    if setup == "foreign":
        store.events[41] = make_event(id=41, guild_id=99)
    cog = make(store)
    interaction = EventInteraction(cog)
    german(interaction)

    run(cog.answer(as_interaction(interaction), 41, "no"))

    assert error_text(interaction) == t(key, "de")
    assert sent_private(interaction)
    assert store.rsvps == {}


def test_a_foreign_event_is_refused_before_anything_is_written() -> None:
    store = FakeStore()
    store.events[41] = make_event(id=41, guild_id=99)
    calls: list[Any] = []

    async def record(*args: Any, **kwargs: Any) -> bool:
        calls.append(args)
        return True

    store.set_rsvp = record  # type: ignore[method-assign]
    cog = make(store)

    run(cog.answer(as_interaction(EventInteraction(cog)), 41, "going"))

    assert calls == []


def test_answering_without_a_store_answers_privately_in_the_language() -> None:
    cog = make(None, bot_db=False)
    interaction = EventInteraction(cog)
    german(interaction)

    run(cog.answer(as_interaction(interaction), 1, "no"))

    assert error_text(interaction) == t("events.off", "de")
    assert sent_private(interaction)


# ----------------------------------------------------------------------------- lists and cancelling


def test_a_list_line_has_the_time_and_a_neutralised_title_cut_at_sixty() -> None:
    unix = int(START.timestamp())
    long = make_event(title="y" * 61, message_id=None)
    linked = make_event(title="Linked", message_id=5)

    assert Events._line(long) == f"{'y' * 59}… · <t:{unix}:R>"
    assert Events._line(long) != Events._line(make_event(title="y" * 60, message_id=None))
    assert Events._line(linked, " · x") == (
        f"[Linked](https://discord.com/channels/11/22/5) · <t:{unix}:R> · x"
    )


def test_who_may_cancel() -> None:
    host = Named(id=33, guild_permissions=discord.Permissions.none())
    manager = Named(id=77, guild_permissions=discord.Permissions(manage_events=True))
    stranger = Named(id=78, guild_permissions=discord.Permissions.none())
    bare = Named(id=79)  # a user object with no permissions attribute at all
    event = make_event(host_id=33)

    assert Events._may_cancel(event, host) is True
    assert Events._may_cancel(event, manager) is True
    assert Events._may_cancel(event, stranger) is False
    assert Events._may_cancel(event, bare) is False
    assert Events._may_cancel(event, Named(id=33)) is True


def test_a_list_reply_is_private_in_the_language() -> None:
    cog = make(FakeStore())
    for name, key in (("events", "events.list_none"), ("myevents", "events.mine_none")):
        ctx = StubContext()
        ctx.interaction = None
        cast("Any", ctx).locale = None
        command(cog, name, ctx)
        assert text(ctx) == t(key, "en-US")
        assert ctx.replies[0][1]["ephemeral"] is True


def test_the_cancel_replies_are_private() -> None:
    store = FakeStore()
    store.events[1] = make_event(id=1, host_id=500)
    cog = make(store)
    for value, key in (("zzz", "events.cancel_missing"), ("1", "events.cancel_denied")):
        ctx = StubContext()
        cast("Any", ctx.author).id = 77
        cast("Any", ctx.author).guild_permissions = discord.Permissions.none()
        command(cog, "cancelevent", ctx, value)
        assert text(ctx) == t(key, "en-US")
        assert ctx.replies[0][1]["ephemeral"] is True


def test_the_cancel_confirmation_is_private_and_names_the_event_cut_at_sixty() -> None:
    store = FakeStore()
    store.events[1] = make_event(id=1, title="z" * 70)
    cog = make(store)
    ctx = StubContext()
    cast("Any", ctx.author).id = 33
    cast("Any", ctx.author).guild_permissions = discord.Permissions.none()

    command(cog, "cancelevent", ctx, "1")

    assert text(ctx) == t("events.cancelled", "en-US", title="z" * 59 + "…")
    assert ctx.replies[0][1]["ephemeral"] is True


# ----------------------------------------------------------------------------- the card message


class Channel(discord.abc.Messageable):
    def __init__(self) -> None:
        self.fetched: list[int] = []
        self.edits: list[dict[str, Any]] = []

    async def _get_channel(self) -> Any:  # pragma: no cover - not used
        return self

    async def fetch_message(self, message_id: int) -> Any:
        self.fetched.append(message_id)

        async def edit(**kwargs: Any) -> None:
            self.edits.append(kwargs)

        return Named(id=message_id, edit=edit)


def test_the_card_is_looked_up_and_redrawn_from_the_stored_event() -> None:
    store = FakeStore()
    event = make_event(id=3, channel_id=222, message_id=9, locale="de")
    store.events[3] = event
    store.rsvps[(3, 55)] = Rsvp(55, "going", 0, "")
    cog = make(store)
    channel = Channel()
    asked: list[int] = []
    bot = cast("Any", cog.bot)

    def get_channel(channel_id: int) -> Channel:
        asked.append(channel_id)
        return channel

    bot.get_channel = get_channel

    run(cog.refresh_card(event, buttons=True))

    assert asked == [222]
    assert channel.fetched == [9]
    (edit,) = channel.edits
    assert "<@55>" in fields_of(edit["embed"])[t("events.card_going", "de", count=1)]
    labels = [cast("Any", item).item.label for item in edit["view"].children]
    assert labels == [t(f"events.button_{a}", "de") for a in ("going", "maybe", "no")]
    assert edit["allowed_mentions"].users is False


def test_a_card_that_cannot_be_redrawn_is_logged_with_the_reason(
    caplog: pytest.LogCaptureFixture,
) -> None:
    store = FakeStore()
    event = make_event(id=3, message_id=9)
    store.events[3] = event
    cog = make(store)

    class Broken(Channel):
        async def fetch_message(self, message_id: int) -> Any:
            raise http_error()

    cast("Any", cog.bot).channels[22] = Broken()

    with caplog.at_level(logging.INFO):
        run(cog.refresh_card(event))

    messages = [r.getMessage() for r in caplog.records]
    assert any(
        m.startswith("Could not update the card of event 3: ") and "boom" in m for m in messages
    )


def test_a_started_card_loses_its_buttons_and_says_so() -> None:
    store = FakeStore()
    event = replace_event(make_event(id=3, message_id=9), status="started")
    store.events[3] = event
    cog = make(store)
    channel = Channel()
    cast("Any", cog.bot).channels[22] = channel

    run(cog.refresh_card(event))

    (edit,) = channel.edits
    assert edit["view"] is None
    assert (edit["embed"].description or "").startswith("**This event has started.**")


# ----------------------------------------------------------------------------- review follow-ups


def test_the_interaction_is_acknowledged_before_any_database_work() -> None:
    order: list[str] = []
    store = FakeStore()
    store.events[41] = make_event(id=41)
    original_get = store.get

    async def get(event_id: int) -> Any:
        order.append("database")
        return await original_get(event_id)

    store.get = get  # type: ignore[method-assign]
    cog = make(store)
    interaction = EventInteraction(cog)
    original_defer = interaction.response.defer

    async def defer(**kwargs: Any) -> None:
        order.append("defer")
        await original_defer(**kwargs)

    interaction.response.defer = defer  # type: ignore[method-assign]

    run(cog.answer(as_interaction(interaction), 41, "maybe"))

    assert order[0] == "defer" and "database" in order
    assert interaction.deferred == [False]  # a plain acknowledgement, no "thinking" message


def test_a_card_drawn_while_someone_else_answered_is_drawn_again() -> None:
    class Racing(FakeStore):
        calls = 0

        async def summary(self, event_id: int) -> Summary:
            Racing.calls += 1
            if Racing.calls == 1:  # the first read is taken before B's answer lands
                return Summary([], [], [])
            return await super().summary(event_id)

    store = Racing()
    store.events[41] = make_event(id=41)
    store.rsvps[(41, 99)] = Rsvp(99, "going", 0, "")
    cog = make(store)
    interaction = EventInteraction(cog, user_id=77)

    run(cog.answer(as_interaction(interaction), 41, "maybe"))

    first, second = [fields_of(e["embed"]) for e in interaction.edited]
    assert first[t("events.card_going", "en-US", count=0)] == t("events.nobody", "en-US")
    assert "<@99>" in second[t("events.card_going", "en-US", count=1)]  # the second read has B


def test_a_card_that_did_not_change_is_drawn_once() -> None:
    store = FakeStore()
    store.events[41] = make_event(id=41)
    cog = make(store)
    interaction = EventInteraction(cog)

    run(cog.answer(as_interaction(interaction), 41, "maybe"))

    assert len(interaction.edited) == 1


def test_a_failing_maybe_click_apologises_instead_of_failing_silently(
    caplog: pytest.LogCaptureFixture,
) -> None:
    store = FakeStore()

    async def boom(event_id: int) -> Any:
        raise RuntimeError("database fell over")

    store.get = boom  # type: ignore[method-assign]
    cog = make(store)
    interaction = EventInteraction(cog)
    german(interaction)

    with caplog.at_level(logging.ERROR):
        run(RsvpButton("maybe", 41).callback(as_interaction(interaction)))

    assert error_text(interaction) == t("events.failed", "de")
    assert "Answering an event failed" in [r.getMessage() for r in caplog.records]


def _server_with(
    ctx: StubContext, hidden: tuple[int, ...] = (), unknown: tuple[int, ...] = ()
) -> None:
    class _Channel:
        def __init__(self, channel_id: int) -> None:
            self.id = channel_id

        def permissions_for(self, member: Any) -> discord.Permissions:
            return discord.Permissions(view_channel=self.id not in hidden)

    cast("Any", ctx.guild).get_channel_or_thread = lambda channel_id: (
        None if channel_id in unknown else _Channel(channel_id)
    )


def test_a_list_hides_events_in_channels_the_person_cannot_see() -> None:
    store = FakeStore()
    store.events[1] = make_event(id=1, title="Open one", channel_id=20)
    store.events[2] = make_event(id=2, title="Staff only", channel_id=21)
    store.events[3] = make_event(id=3, title="Gone channel", channel_id=22)
    for event_id in (1, 2, 3):
        store.rsvps[(event_id, 33)] = Rsvp(33, "going", 0, "")
    cog = make(store)
    for name in ("events", "myevents"):
        ctx = StubContext()
        _server_with(ctx, hidden=(21,), unknown=(22,))

        command(cog, name, ctx)

        shown = ctx.replies[0][1]["embed"].description
        assert "Open one" in shown
        assert "Staff only" not in shown and "Gone channel" not in shown


def test_a_list_with_only_hidden_events_looks_empty() -> None:
    store = FakeStore()
    store.events[1] = make_event(id=1, channel_id=21)
    store.rsvps[(1, 33)] = Rsvp(33, "going", 0, "")
    cog = make(store)
    for name, key in (("events", "events.list_none"), ("myevents", "events.mine_none")):
        ctx = StubContext()
        _server_with(ctx, hidden=(21,))

        command(cog, name, ctx)

        assert text(ctx) == t(key, "en-US")


def test_a_title_cannot_close_its_link_label_and_open_another_link() -> None:
    event = make_event(title="a](https://evil.example) b [c", message_id=5)

    line = Events._line(event)

    assert line.startswith(
        "[a\\](https://evil.example) b \\[c](https://discord.com/channels/11/22/5)"
    )
    assert line.count("](") == 2  # the escaped one in the label, and the real link


@pytest.mark.parametrize("value", ["²", "٣", "9" * 30, "1" * 19, " ", "1 2"])
def test_odd_numbers_typed_to_cancelevent_are_not_found_not_a_crash(value: str) -> None:
    cog = make(FakeStore())
    ctx = StubContext()
    cast("Any", ctx.author).id = 33
    cast("Any", ctx.author).guild_permissions = discord.Permissions.none()

    command(cog, "cancelevent", ctx, value)

    assert text(ctx) == t("events.cancel_missing", "en-US")


def test_the_longest_accepted_event_id_is_eighteen_digits() -> None:
    store = FakeStore()
    store.events[10**17] = make_event(id=10**17)
    cog = make(store)
    ctx = StubContext()
    cast("Any", ctx.author).id = 33
    cast("Any", ctx.author).guild_permissions = discord.Permissions.none()

    command(cog, "cancelevent", ctx, str(10**17))

    assert store.cancelled == [10**17]


def test_a_time_the_clocks_skip_is_explained_in_the_language(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cog = make(FakeStore())
    use(cog, monkeypatch)
    interaction = EventInteraction(cog)
    german(interaction)

    create_directly(cog, interaction, when="2027-03-28 02:30", zone="Europe/Berlin")

    assert error_text(interaction) == t("events.when_gap", "de")


def test_every_redraw_of_the_card_pings_nobody_and_uses_the_events_language() -> None:
    class Racing(FakeStore):
        calls = 0

        async def summary(self, event_id: int) -> Summary:
            Racing.calls += 1
            if Racing.calls == 1:
                return Summary([], [], [])
            return await super().summary(event_id)

    store = Racing()
    store.events[41] = make_event(id=41, locale="de")
    store.rsvps[(41, 99)] = Rsvp(99, "going", 0, "")
    cog = make(store)
    interaction = EventInteraction(cog, user_id=77)

    run(cog.answer(as_interaction(interaction), 41, "maybe"))

    first, second = interaction.edited
    for edit in (first, second):
        allowed = edit["allowed_mentions"]
        assert (allowed.everyone, allowed.users, allowed.roles) == (False, False, False)
        assert t("events.card_when", "de") in fields_of(edit["embed"])  # the event's language


def test_the_list_checks_the_view_permission_of_the_person_asking() -> None:
    store = FakeStore()
    store.events[1] = make_event(id=1, channel_id=20)
    cog = make(store)
    asked: list[Any] = []

    class _Channel:
        def permissions_for(self, member: Any) -> discord.Permissions:
            asked.append(member)
            return discord.Permissions(view_channel=True)

    ctx = StubContext()
    cast("Any", ctx.guild).get_channel_or_thread = lambda channel_id: _Channel()

    command(cog, "events", ctx)

    assert asked == [ctx.author]
