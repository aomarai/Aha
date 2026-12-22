"""Event sign-ups: ``/event``, ``/editevent``, ``/events``, ``/myevents`` and ``/cancelevent``
(#183, #200).

``/event`` opens a modal (title, date and time, timezone, description) and posts an event card in
the channel with three buttons: Going, Maybe and Can't go. Going opens a second small modal for the
number of guests and a note; the other two answer at once. Every answer re-renders the card from the
database, so what people see is always the stored state. With a role (#201) the card and the
reminder also ping that role's members.

Nothing about an event lives in memory. A button's ``custom_id`` carries only the answer and the
event id (``aha:rsvp:<answer>:<event id>``), registered as a dynamic item, so a click that lands on
another pod or after a restart works (docs/components.md, rule 1). A modal is the one exception
(rule 5): it is in memory for as long as it takes someone to fill it in. The create modal carries
the lead time plus the small role fields the command resolved (#201), the Going modal only the
event id, and the edit modal the event id, the version it was prefilled from and the role change
(#200 — its prefill read is the documented exception); ``on_submit`` reads everything else from the
database again, so a stale modal can at worst be refused.

The reminder, start and purge steps run as scheduled jobs: see :func:`setup` and
:mod:`aha.eventstore`.
"""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Awaitable
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any, ClassVar

import discord
from discord import app_commands
from discord.ext import commands

from aha import embeds, logctx
from aha.bot import AhaBot
from aha.commands import hybrid_command
from aha.durations import DurationError, parse_duration
from aha.eventstore import (
    KIND,
    Event,
    EventChanges,
    EventConflictError,
    EventLimitError,
    EventStore,
    Rsvp,
    Summary,
)
from aha.eventtime import WhenError, parse_when, resolve_zone
from aha.i18n import DEFAULT_LOCALE, locale_of, t
from aha.jobstore import Job
from aha.replies import reply, respond
from aha.scheduler import UnknownStageError
from aha.textutil import clip, plain

__all__ = [
    "DEFAULT_LEAD",
    "GUEST_LIMIT",
    "MAX_LEAD",
    "MAX_OPEN_GUILD",
    "MAX_OPEN_HOST",
    "PURGE_AFTER",
    "CreateModal",
    "EditModal",
    "Events",
    "GoingModal",
    "RsvpButton",
    "render",
    "rsvp_view",
    "setup",
]

log = logging.getLogger(__name__)
audit = logging.getLogger("aha.audit")

#: Most open events a server, and one host in it, may have.
MAX_OPEN_GUILD = 25
MAX_OPEN_HOST = 10

#: How long before the start the reminder goes out, unless the host says otherwise, and its limit.
DEFAULT_LEAD = timedelta(hours=1)
MAX_LEAD = timedelta(days=7)

#: Most guests one person may bring, and the longest note and description.
GUEST_LIMIT = 9
NOTE_LIMIT = 200
DESCRIPTION_LIMIT = 1000
TITLE_LIMIT = 100

#: How long an event (started or cancelled) is kept before it and its answers are deleted.
PURGE_AFTER = timedelta(days=7)

#: A reminder is split into messages of at most this many characters of mentions, and at most this
#: many messages are sent (the rest of a very large event is not pinged).
_MENTION_ROOM = 1600
_REMINDER_MESSAGES = 5

#: The longest event id typed to /cancelevent (a Postgres bigint has 19 digits).
_ID_DIGITS = 18

#: How many events a list reads before hiding those in channels the person cannot see.
_SCAN_LIMIT = 100

#: How many events a list shows, and Discord's cap on autocomplete choices.
LIST_LIMIT = 10
_CHOICES = 25

#: Room for the people of one answer in an embed field (Discord allows 1024 characters).
_FIELD_ROOM = 1000

#: How long the prefill read of ``/editevent`` may take before the command answers "busy" instead
#: of opening the form (docs/components.md, Modals: the one database read before a modal).
_PREFILL_SECONDS = 1.5

ANSWERS = ("going", "maybe", "no")

#: The ``ping`` choice of /event, and the modes whose reminder pings the role (#201).
PING_MODES = ("attendees", "role", "both")
PING_ROLES = ("role", "both")

#: /editevent's ``role`` parameter: leave the stored role alone, or clear it (#201).
_ROLE_KEEP = "keep"
_ROLE_CLEAR = "clear"


def utcnow() -> datetime:
    """Return the current time in UTC (a seam for tests)."""
    return datetime.now(UTC)


def _unix(moment: datetime) -> int:
    return int(moment.timestamp())


def _format_lead(seconds: int) -> str:
    """A lead in seconds as text the edit form accepts back (``5400`` -> ``1h 30m``)."""
    parts = []
    for unit, size in (("d", 86400), ("h", 3600), ("m", 60), ("s", 1)):
        value, seconds = divmod(seconds, size)
        if value:
            parts.append(f"{value}{unit}")
    return " ".join(parts) or "0s"  # /event never stores zero, but the form stays honest


def _prefill_when(event: Event) -> str:
    """The stored start as the edit form's text, in the event's own timezone (UTC before #200)."""
    zone = resolve_zone(event.zone or "")
    return f"{event.starts_at.astimezone(zone):%Y-%m-%d %H:%M}"


def _changed_fields(old: Event, updated: Event) -> list[str]:
    """The names of the fields an edit changed (never their values: the audit trail names)."""
    return [
        name
        for name in (
            "title",
            "description",
            "starts_at",
            "lead_seconds",
            "zone",
            "ping_role_id",
            "ping_mode",
        )
        if getattr(old, name) != getattr(updated, name)
    ]


def _person(rsvp: Rsvp) -> str:
    """One line for one answer: the mention, the guests they bring and their note."""
    text = f"<@{rsvp.user_id}>"
    if rsvp.guests:
        text += f" (+{rsvp.guests})"
    if rsvp.note:
        text += f" · {clip(plain(rsvp.note), 40)}"
    return text


def _people(answers: list[Rsvp], locale: str) -> str:
    """The people who gave one answer, as many as fit in an embed field, then "+N more"."""
    if not answers:
        return t("events.nobody", locale)
    lines = [_person(rsvp) for rsvp in answers]
    everyone = "\n".join(lines)
    if len(everyone) <= _FIELD_ROOM:
        return everyone
    count = len(lines)
    shown = 0  # the "+N more" marker alone always fits; add a line while it still does after it
    used = 0
    for line in lines[:-1]:  # all of them fit only if ``everyone`` did, which returned above
        marker = t("events.more", locale, count=count - shown - 1)
        if used + len(line) + 1 + len(marker) > _FIELD_ROOM:
            break
        used += len(line) + 1
        shown += 1
    return "\n".join([*lines[:shown], t("events.more", locale, count=count - shown)])


def render(event: Event, summary: Summary, locale: str = DEFAULT_LOCALE) -> discord.Embed:
    """The event card, built from stored data only (never from what a click said)."""
    unix = _unix(event.starts_at)
    notice = {
        "cancelled": t("events.card_cancelled", locale),
        "started": t("events.card_started", locale),
    }.get(event.status)
    description = plain(clip(event.description, DESCRIPTION_LIMIT))
    if notice:
        description = f"**{notice}**\n\n{description}".strip()
    fields: list[tuple[str, str, bool]] = [
        (t("events.card_when", locale), f"<t:{unix}:F> (<t:{unix}:R>)", False),
        (t("events.card_host", locale), f"<@{event.host_id}>", True),
    ]
    if event.ping_mode in PING_ROLES and event.ping_role_id is not None:
        # The card shows whom it pings (#201); a mention inside an embed never notifies.
        who = f"<@&{event.ping_role_id}>"
        if event.ping_mode == "both":
            who = f"{who} + {t('events.card_pings_people', locale)}"
        fields.append((t("events.card_pings", locale), who, True))
    fields += [
        (
            t("events.card_going", locale, count=summary.headcount),
            _people(summary.going, locale),
            True,
        ),
        (
            t("events.card_maybe", locale, count=len(summary.maybe)),
            _people(summary.maybe, locale),
            True,
        ),
        (
            t("events.card_no", locale, count=len(summary.no)),
            _people(summary.no, locale),
            True,
        ),
    ]
    builder = embeds.warning if event.status == "cancelled" else embeds.info
    return builder(description, title=plain(clip(event.title, TITLE_LIMIT)), fields=fields)


class RsvpButton(
    discord.ui.DynamicItem[discord.ui.Button[Any]],
    template=r"aha:rsvp:(?P<answer>going|maybe|no):(?P<event>\d+)",
):
    """Going, Maybe and Can't go under an event card.

    The ``custom_id`` is ``aha:rsvp:<answer>:<event id>``; everything else is read from the
    database on each click.
    """

    _STYLES: ClassVar[dict[str, discord.ButtonStyle]] = {
        "going": discord.ButtonStyle.success,
        "maybe": discord.ButtonStyle.secondary,
        "no": discord.ButtonStyle.danger,
    }

    def __init__(self, answer: str, event_id: int, locale: str = DEFAULT_LOCALE) -> None:
        super().__init__(
            discord.ui.Button(
                label=t(f"events.button_{answer}", locale),
                style=self._STYLES[answer],
                custom_id=f"aha:rsvp:{answer}:{event_id}",
            )
        )
        self.answer = answer
        self.event_id = event_id

    @classmethod
    async def from_custom_id(
        cls,
        interaction: discord.Interaction[Any],
        item: discord.ui.Item[Any],
        match: re.Match[str],
        /,
    ) -> RsvpButton:
        """Rebuild the button from a ``custom_id`` that matched the template."""
        return cls(match["answer"], int(match["event"]))

    async def callback(self, interaction: discord.Interaction[Any]) -> None:
        """Open the Going modal, or record Maybe and Can't go right away."""
        logctx.bind_interaction(interaction)
        locale = locale_of(interaction)
        if self.answer == "going":
            # Opening a modal must be the first response, so no database work happens before it.
            await interaction.response.send_modal(GoingModal(self.event_id, locale))
            return
        cog = interaction.client.get_cog("Events")
        if not isinstance(cog, Events):
            await respond(interaction, embed=embeds.error(t("events.off", locale)), ephemeral=True)
            return
        await _guard(
            interaction, "Answering an event", cog.answer(interaction, self.event_id, self.answer)
        )


async def _guard(interaction: discord.Interaction[Any], what: str, work: Awaitable[None]) -> None:
    """Run ``work``; if it fails unexpectedly, log it and still answer the person.

    A modal's own ``on_error`` cannot be overridden in a type-correct way, and without it a failure
    leaves Discord showing "Something went wrong" with nothing in our logs.
    """
    try:
        await work
    except Exception:
        log.exception("%s failed", what)
        try:
            message = embeds.error(t("events.failed", locale_of(interaction)))
            await respond(interaction, embed=message, ephemeral=True)
        except discord.HTTPException:
            log.warning("Could not tell the user that %s failed", what)


def _field(label: str, **options: Any) -> tuple[discord.ui.Label[Any], discord.ui.TextInput[Any]]:
    """A labelled text box for a modal (``TextInput.label`` is deprecated in favour of a Label)."""
    box: discord.ui.TextInput[Any] = discord.ui.TextInput(**options)
    return discord.ui.Label(text=label, component=box), box


def _mention_chunks(people: list[int], first_reserve: int = 0) -> list[list[int]]:
    """Split mentions into messages that fit the reminder's mention room.

    ``first_reserve`` keeps that many characters of the first message free for what travels with
    the mentions there: the role mention of #201.
    """
    chunks: list[list[int]] = [[]]
    used = 0
    for user_id in people:
        mention_length = len(f"<@{user_id}>") + 1
        room = _MENTION_ROOM - (first_reserve if len(chunks) == 1 else 0)
        if chunks[-1] and used + mention_length > room:
            chunks.append([])
            used = 0
        chunks[-1].append(user_id)
        used += mention_length
    return chunks


def _role_refusal(interaction: discord.Interaction[Any], role: discord.Role | None) -> str | None:
    """The i18n key for why ``role`` cannot be pinged for an event, or ``None`` when it can (#201).

    A host must not be able to use the bot to ping a role they could not ping themselves (Manage
    Events does not imply Mention Everyone): the role must be from this server, not ``@everyone``,
    not managed, and either mentionable or mentionable by the invoker -- who then needs Mention
    Everyone. When the role is not mentionable, Aha needs Mention Everyone too, since the bot is
    the one sending.
    """
    guild = interaction.guild
    if role is None or guild is None or role.guild.id != guild.id:
        return "events.role_missing"
    if role.id == guild.default_role.id:
        return "events.role_everyone"
    if role.managed:
        return "events.role_managed"
    if role.mentionable:
        return None
    if not interaction.permissions.mention_everyone:
        return "events.role_not_mentionable"
    channel = interaction.channel
    me = guild.me
    if (
        me is None
        or not isinstance(channel, (discord.abc.GuildChannel, discord.Thread))
        or not channel.permissions_for(me).mention_everyone
    ):
        return "events.role_need_permission"
    return None


async def _editable_choices(
    store: EventStore, guild_id: int, user: Any, needle: str
) -> list[app_commands.Choice[str]]:
    """The open events of a server ``user`` may cancel or edit, as picker choices (#200)."""
    choices = []
    for event in await store.list_upcoming(guild_id, 100):
        if not Events._may_cancel(event, user):
            continue
        if needle and needle not in event.title.lower():
            continue
        label = f"{event.title} · {event.starts_at:%Y-%m-%d %H:%M} UTC"
        choices.append(app_commands.Choice(name=clip(label, 100), value=str(event.id)))
    return choices[:_CHOICES]


def rsvp_view(event_id: int, locale: str = DEFAULT_LOCALE) -> discord.ui.View:
    """The three buttons for an event card."""
    view = discord.ui.View(timeout=None)
    for answer in ANSWERS:
        view.add_item(RsvpButton(answer, event_id, locale))
    return view


class GoingModal(discord.ui.Modal):
    """Asks how many guests and an optional note when someone presses Going."""

    def __init__(self, event_id: int, locale: str = DEFAULT_LOCALE) -> None:
        super().__init__(title=t("events.going_title", locale), timeout=300)
        # In memory on purpose (docs/components.md, rule 5): it holds only the event id.
        self.event_id = event_id
        guests, self.guests_input = _field(
            t("events.guests_label", locale, limit=GUEST_LIMIT),
            default="0",
            max_length=2,
            required=False,
        )
        note, self.note_input = _field(
            t("events.note_label", locale),
            style=discord.TextStyle.paragraph,
            max_length=NOTE_LIMIT,
            required=False,
        )
        self.add_item(guests)
        self.add_item(note)

    async def on_submit(self, interaction: discord.Interaction[Any]) -> None:
        """Record the answer, unless the guest count is not a number from 0 to 9."""
        logctx.bind_interaction(interaction)
        locale = locale_of(interaction)
        raw = (self.guests_input.value or "0").strip() or "0"
        if not raw.isascii() or not raw.isdigit() or int(raw) > GUEST_LIMIT:
            message = t("events.guests_invalid", locale, limit=GUEST_LIMIT)
            await respond(interaction, embed=embeds.error(message), ephemeral=True)
            return
        cog = interaction.client.get_cog("Events")
        if not isinstance(cog, Events):
            await respond(interaction, embed=embeds.error(t("events.off", locale)), ephemeral=True)
            return
        note = " ".join((self.note_input.value or "").split())
        await _guard(
            interaction,
            "Answering Going",
            cog.answer(interaction, self.event_id, "going", guests=int(raw), note=note),
        )


class CreateModal(discord.ui.Modal):
    """The form behind ``/event``: title, date and time, timezone and description (#201)."""

    def __init__(
        self,
        lead: timedelta,
        locale: str = DEFAULT_LOCALE,
        *,
        role_id: int | None = None,
        ping_mode: str = "attendees",
    ) -> None:
        super().__init__(title=t("events.create_title", locale), timeout=600)
        # In memory on purpose (docs/components.md, rule 5): the lead time, and the small role
        # fields the command already validated -- an id and a mode, nothing else.
        self.lead = lead
        self.role_id = role_id
        self.ping_mode = ping_mode
        rows = [
            _field(t("events.field_title", locale), max_length=TITLE_LIMIT),
            _field(
                t("events.field_when", locale),
                placeholder=t("events.when_placeholder", locale),
                max_length=40,
            ),
            _field(t("events.field_zone", locale), default="UTC", max_length=40, required=False),
            _field(
                t("events.field_description", locale),
                style=discord.TextStyle.paragraph,
                max_length=DESCRIPTION_LIMIT,
                required=False,
            ),
        ]
        self.name_input = rows[0][1]
        self.when_input = rows[1][1]
        self.zone_input = rows[2][1]
        self.description_input = rows[3][1]
        for label, _ in rows:
            self.add_item(label)

    async def on_submit(self, interaction: discord.Interaction[Any]) -> None:
        """Validate the form, create the event and post its card."""
        logctx.bind_interaction(interaction)
        cog = interaction.client.get_cog("Events")
        if not isinstance(cog, Events):
            locale = locale_of(interaction)
            await respond(interaction, embed=embeds.error(t("events.off", locale)), ephemeral=True)
            return
        form = cog.create(
            interaction,
            title=" ".join(self.name_input.value.split()),
            when=self.when_input.value,
            zone=self.zone_input.value or "",
            description=self.description_input.value or "",
            lead=self.lead,
            role_id=self.role_id,
            ping_mode=self.ping_mode,
        )
        await _guard(interaction, "Creating an event", form)


class EditModal(discord.ui.Modal):
    """The form behind ``/editevent``, prefilled with what the event stores today (#200).

    The prefill read happened before ``send_modal`` under ``asyncio.timeout`` (the documented
    exception in docs/components.md, Modals), so the modal carries only the event id, the version
    it was prefilled from and the role change the command resolved (#201), and ``on_submit``
    re-reads and re-validates everything. The form has no role row: Discord allows five rows and
    the form fills them all, so the small value travels with the modal instead.
    """

    def __init__(
        self, event: Event, locale: str = DEFAULT_LOCALE, *, role: str = _ROLE_KEEP
    ) -> None:
        super().__init__(title=t("events.edit_title", locale), timeout=600)
        self.event_id = event.id
        self.version = event.version
        self.role = role
        rows = [
            _field(
                t("events.field_title", locale),
                default=clip(event.title, TITLE_LIMIT),
                max_length=TITLE_LIMIT,
            ),
            _field(
                t("events.field_when", locale),
                default=_prefill_when(event),
                placeholder=t("events.when_placeholder", locale),
                max_length=40,
            ),
            _field(
                t("events.field_zone", locale),
                default=event.zone or "UTC",
                max_length=40,
                required=False,
            ),
            _field(
                t("events.field_description", locale),
                default=clip(event.description, DESCRIPTION_LIMIT),
                style=discord.TextStyle.paragraph,
                max_length=DESCRIPTION_LIMIT,
                required=False,
            ),
            _field(
                t("events.field_lead", locale),
                default=_format_lead(event.lead_seconds),
                max_length=20,
            ),
        ]
        self.name_input = rows[0][1]
        self.when_input = rows[1][1]
        self.zone_input = rows[2][1]
        self.description_input = rows[3][1]
        self.lead_input = rows[4][1]
        for label, _ in rows:
            self.add_item(label)

    async def on_submit(self, interaction: discord.Interaction[Any]) -> None:
        """Validate the form, apply the edit and tell the channel when the start moved."""
        logctx.bind_interaction(interaction)
        cog = interaction.client.get_cog("Events")
        if not isinstance(cog, Events):
            locale = locale_of(interaction)
            await respond(interaction, embed=embeds.error(t("events.off", locale)), ephemeral=True)
            return
        form = cog.apply_edit(
            interaction,
            self.event_id,
            self.version,
            title=" ".join(self.name_input.value.split()),
            when=self.when_input.value,
            zone=self.zone_input.value or "",
            description=self.description_input.value or "",
            lead=self.lead_input.value,
            role=self.role,
        )
        await _guard(interaction, "Editing an event", form)


class Events(commands.Cog):
    """Create events, collect answers, edit them, list and cancel them."""

    def __init__(self, bot: AhaBot, store: EventStore | None = None) -> None:
        self.bot = bot
        self._store = store if store is not None else (EventStore(bot.db) if bot.db else None)

    async def _require_store(self, ctx: commands.Context[commands.Bot]) -> EventStore | None:
        """Return the store, or tell the user events are off in this deployment."""
        if self._store is None:
            await reply(
                ctx, embed=embeds.error(t("events.unavailable", locale_of(ctx))), ephemeral=True
            )
        return self._store

    # -- /event -----------------------------------------------------------------------------------

    @hybrid_command(
        name="event",
        description="Create an event people can sign up for.",
        extras={"category": "Info"},
    )
    @app_commands.describe(
        lead="How long before the start to remind people, like 30m or 1d.",
        role="Ping a role when the event is posted and reminded.",
        ping="Who the reminder pings: the people who answered, the role, or both.",
    )
    @app_commands.choices(
        ping=[
            app_commands.Choice(name="Attendees", value="attendees"),
            app_commands.Choice(name="Role", value="role"),
            app_commands.Choice(name="Role and attendees", value="both"),
        ]
    )
    @app_commands.default_permissions(manage_events=True)
    @app_commands.checks.has_permissions(manage_events=True)
    @commands.guild_only()
    @commands.has_permissions(manage_events=True)
    @commands.cooldown(1, 30, commands.BucketType.user)
    async def event(
        self,
        ctx: commands.Context[commands.Bot],
        lead: str = "1h",
        role: discord.Role | None = None,
        ping: str = "attendees",
    ) -> None:
        """Open the create form (a modal, so only a slash command can show it)."""
        locale = locale_of(ctx)
        if await self._require_store(ctx) is None:
            return
        if ctx.interaction is None:
            await reply(ctx, embed=embeds.error(t("events.slash_only", locale)), ephemeral=True)
            return
        try:
            delay = parse_duration(lead)
        except DurationError:
            delay = None
        if delay is None or delay > MAX_LEAD:
            message = t("events.lead_invalid", locale, limit="7d")
            await reply(ctx, embed=embeds.error(message), ephemeral=True)
            return
        if ping not in PING_MODES:
            await reply(ctx, embed=embeds.error(t("events.ping_invalid", locale)), ephemeral=True)
            return
        if role is not None:
            refusal = _role_refusal(ctx.interaction, role)
            if refusal is not None:
                await reply(
                    ctx,
                    embed=embeds.error(t(refusal, locale, role=role.mention)),
                    ephemeral=True,
                )
                return
        role_id = role.id if role is not None else None
        await ctx.interaction.response.send_modal(
            CreateModal(delay, locale, role_id=role_id, ping_mode=ping)
        )

    async def create(
        self,
        interaction: discord.Interaction[Any],
        *,
        title: str,
        when: str,
        zone: str,
        description: str,
        lead: timedelta,
        role_id: int | None = None,
        ping_mode: str = "attendees",
    ) -> None:
        """Create the event from the submitted form and post its card in this channel."""
        locale = locale_of(interaction)
        store = self._store
        if store is None or interaction.guild_id is None or interaction.channel_id is None:
            await respond(
                interaction, embed=embeds.error(t("events.unavailable", locale)), ephemeral=True
            )
            return
        now = utcnow()
        try:
            tz = resolve_zone(zone)
            starts_at = parse_when(when, tz, now)
        except WhenError as error:
            await respond(interaction, embed=embeds.error(t(error.key, locale)), ephemeral=True)
            return
        if not title:
            await respond(
                interaction, embed=embeds.error(t("events.title_empty", locale)), ephemeral=True
            )
            return
        # The role is re-validated here, not only in the command: the modal can sit for minutes
        # (docs/components.md, rule 5 -- a stale modal is at worst refused).
        if ping_mode not in PING_MODES:
            ping_mode = "attendees"
        role = None
        if role_id is not None:
            guild = interaction.guild
            role = guild.get_role(role_id) if guild is not None else None
            refusal = _role_refusal(interaction, role)
            if refusal is not None:
                message = t(refusal, locale, role=role.mention if role is not None else "")
                await respond(interaction, embed=embeds.error(message), ephemeral=True)
                return
        if role is None:
            ping_mode = "attendees"  # a mode that pings a role needs the role (#201)
        ping_role_id = role.id if role is not None else None
        remind_at = starts_at - lead
        stage, run_at = (
            ("remind", remind_at)
            if remind_at > now + timedelta(minutes=1)
            else (
                "start",
                starts_at,
            )
        )
        try:
            event_id = await store.create(
                guild_id=interaction.guild_id,
                channel_id=interaction.channel_id,
                host_id=interaction.user.id,
                title=title,
                description=description.strip(),
                starts_at=starts_at,
                lead_seconds=int(lead.total_seconds()),
                locale=locale,
                zone=tz.key,
                ping_role_id=ping_role_id,
                ping_mode=ping_mode,
                run_at=run_at,
                payload={"stage": stage},
                guild_limit=MAX_OPEN_GUILD,
                host_limit=MAX_OPEN_HOST,
            )
        except EventLimitError as error:
            key = "events.limit_guild" if error.scope == "guild" else "events.limit_host"
            message = t(key, locale, limit=error.limit)
            await respond(interaction, embed=embeds.error(message), ephemeral=True)
            return
        event = await store.get(event_id)
        if event is None:  # deleted in the instant since it was created
            await respond(
                interaction, embed=embeds.error(t("events.failed", locale)), ephemeral=True
            )
            return
        try:
            embed = render(event, Summary([], [], []), locale)
            view = rsvp_view(event_id, locale)
            if ping_role_id is not None and ping_mode in PING_ROLES:
                # The one deliberate ping of the flow: the card notifies the role's members
                # (#201). ``respond`` forces ``AllowedMentions.none()``, so this goes out directly.
                await interaction.response.send_message(
                    f"<@&{ping_role_id}>",
                    embed=embed,
                    view=view,
                    allowed_mentions=discord.AllowedMentions(
                        everyone=False,
                        users=False,
                        roles=[discord.Object(id=ping_role_id)],
                    ),
                )
            else:
                await respond(interaction, embed=embed, view=view)
            card = await interaction.original_response()
        except discord.HTTPException:
            log.warning("Could not post the card of event %s; cancelling it", event_id)
            await store.cancel(event_id, utcnow() + PURGE_AFTER)
            return
        await store.set_message(event_id, card.id)

    # -- answering --------------------------------------------------------------------------------

    async def answer(
        self,
        interaction: discord.Interaction[Any],
        event_id: int,
        response: str,
        *,
        guests: int = 0,
        note: str = "",
    ) -> None:
        """Record someone's answer, redraw the card, and tell them privately what they said.

        The interaction is acknowledged first (the database may be slow, and Discord wants an answer
        within three seconds), and the card is read again after it was drawn: two people answering
        at the same moment on different pods must not leave the card showing a stale list.
        """
        locale = locale_of(interaction)
        store = self._store
        await interaction.response.defer()
        if store is None:
            await respond(interaction, embed=embeds.error(t("events.off", locale)), ephemeral=True)
            return
        event = await store.get(event_id)
        if event is None:
            await respond(interaction, embed=embeds.error(t("events.gone", locale)), ephemeral=True)
            return
        if event.guild_id != interaction.guild_id or not await store.set_rsvp(
            event_id, interaction.user.id, response, guests=guests, note=note
        ):
            await respond(
                interaction, embed=embeds.error(t("events.closed", locale)), ephemeral=True
            )
            return
        summary = await store.summary(event_id)
        await interaction.edit_original_response(
            embed=render(event, summary, event.locale),
            allowed_mentions=discord.AllowedMentions.none(),
        )
        latest = await store.summary(event_id)
        if latest != summary:  # someone else answered while this card was being drawn
            await interaction.edit_original_response(
                embed=render(event, latest, event.locale),
                allowed_mentions=discord.AllowedMentions.none(),
            )
        text = t(f"events.answered_{response}", locale, title=plain(clip(event.title, 60)))
        await respond(interaction, embed=embeds.success(text), ephemeral=True)

    # -- lists ------------------------------------------------------------------------------------

    @staticmethod
    def _line(event: Event, extra: str = "") -> str:
        unix = _unix(event.starts_at)
        url = (
            f"https://discord.com/channels/{event.guild_id}/{event.channel_id}/{event.message_id}"
            if event.message_id
            else ""
        )
        title = plain(clip(event.title, 60))
        # ``plain`` leaves square brackets alone: a title could close the label and add a link.
        escaped = title.replace("[", "\\[").replace("]", "\\]")
        label = f"[{escaped}]({url})" if url else title
        return f"{label} · <t:{unix}:R>{extra}"

    @staticmethod
    def _visible(guild: Any, member: Any, events: list[Event]) -> list[Event]:
        """The events in channels the person can see (a title must not leak from a private one)."""
        shown = []
        for event in events:
            channel = guild.get_channel_or_thread(event.channel_id)
            if channel is not None and channel.permissions_for(member).view_channel:
                shown.append(event)
        return shown

    @hybrid_command(
        name="events",
        description="List this server's upcoming events.",
        extras={"category": "Info"},
    )
    @commands.guild_only()
    @commands.cooldown(1, 5, commands.BucketType.user)
    async def events(self, ctx: commands.Context[commands.Bot]) -> None:
        """List the server's open events, soonest first (private to the asker)."""
        store = await self._require_store(ctx)
        if store is None or ctx.guild is None:
            return
        locale = locale_of(ctx)
        upcoming = self._visible(
            ctx.guild, ctx.author, await store.list_upcoming(ctx.guild.id, _SCAN_LIMIT)
        )[:LIST_LIMIT]
        if not upcoming:
            await reply(ctx, embed=embeds.info(t("events.list_none", locale)), ephemeral=True)
            return
        text = "\n".join(self._line(event) for event in upcoming)
        await reply(
            ctx, embed=embeds.info(text, title=t("events.list_title", locale)), ephemeral=True
        )

    @hybrid_command(
        name="myevents",
        description="List the events you answered.",
        extras={"category": "Info"},
    )
    @commands.guild_only()
    @commands.cooldown(1, 5, commands.BucketType.user)
    async def myevents(self, ctx: commands.Context[commands.Bot]) -> None:
        """List the open events of this server the invoker answered, with their answer."""
        store = await self._require_store(ctx)
        if store is None or ctx.guild is None:
            return
        locale = locale_of(ctx)
        answered = await store.list_for_user(ctx.author.id, ctx.guild.id, _SCAN_LIMIT)
        allowed = {e.id for e in self._visible(ctx.guild, ctx.author, [e for e, _ in answered])}
        mine = [(event, rsvp) for event, rsvp in answered if event.id in allowed][:LIST_LIMIT]
        if not mine:
            await reply(ctx, embed=embeds.info(t("events.mine_none", locale)), ephemeral=True)
            return
        lines = []
        for event, rsvp in mine:
            answer = t(f"events.button_{rsvp.response}", locale)
            guests = f" (+{rsvp.guests})" if rsvp.guests else ""
            lines.append(self._line(event, f" · **{answer}**{guests}"))
        await reply(
            ctx,
            embed=embeds.info("\n".join(lines), title=t("events.mine_title", locale)),
            ephemeral=True,
        )

    # -- /cancelevent -----------------------------------------------------------------------------

    @staticmethod
    def _may_cancel(event: Event, user: Any) -> bool:
        """The host, or anyone with Manage Events, may cancel or edit an event (#200)."""
        permissions = getattr(user, "guild_permissions", None)
        return event.host_id == user.id or bool(permissions and permissions.manage_events)

    @hybrid_command(
        name="cancelevent",
        description="Cancel one of your events.",
        extras={"category": "Info"},
    )
    @app_commands.describe(event="The event to cancel.")
    @commands.guild_only()
    @commands.cooldown(1, 5, commands.BucketType.user)
    async def cancelevent(self, ctx: commands.Context[commands.Bot], event: str) -> None:
        """Cancel an open event: the card loses its buttons and its jobs are deleted."""
        store = await self._require_store(ctx)
        if store is None or ctx.guild is None:
            return
        locale = locale_of(ctx)
        wanted = event.strip()
        valid = wanted.isascii() and wanted.isdigit() and len(wanted) <= _ID_DIGITS
        found = await store.get(int(wanted)) if valid else None
        if found is None or found.guild_id != ctx.guild.id or found.status != "open":
            await reply(ctx, embed=embeds.error(t("events.cancel_missing", locale)), ephemeral=True)
            return
        if not self._may_cancel(found, ctx.author):
            await reply(ctx, embed=embeds.error(t("events.cancel_denied", locale)), ephemeral=True)
            return
        cancelled = await store.cancel(found.id, utcnow() + PURGE_AFTER)
        if cancelled is None:  # someone else cancelled it a moment ago
            await reply(ctx, embed=embeds.error(t("events.cancel_missing", locale)), ephemeral=True)
            return
        await self.refresh_card(cancelled)
        title = plain(clip(cancelled.title, 60))
        await reply(
            ctx, embed=embeds.success(t("events.cancelled", locale, title=title)), ephemeral=True
        )

    @cancelevent.autocomplete("event")
    async def cancel_autocomplete(
        self, interaction: discord.Interaction[Any], current: str
    ) -> list[app_commands.Choice[str]]:
        """Offer the open events this person may cancel (the value is the event id)."""
        store = self._store
        if store is None or interaction.guild_id is None:
            return []
        return await _editable_choices(
            store, interaction.guild_id, interaction.user, current.strip().lower()
        )

    # -- /editevent -------------------------------------------------------------------------------

    @hybrid_command(
        name="editevent",
        description="Edit one of your events.",
        extras={"category": "Info"},
    )
    @app_commands.describe(
        event="The event to edit.",
        role="The role to ping: leave it to keep, or pick to change or clear it.",
    )
    @commands.guild_only()
    @commands.cooldown(1, 5, commands.BucketType.user)
    async def editevent(
        self, ctx: commands.Context[commands.Bot], event: str, role: str = ""
    ) -> None:
        """Open the edit form, prefilled with the event's stored values (#200)."""
        store = await self._require_store(ctx)
        if store is None or ctx.guild is None:
            return
        locale = locale_of(ctx)
        if ctx.interaction is None:
            await reply(
                ctx, embed=embeds.error(t("events.slash_only_edit", locale)), ephemeral=True
            )
            return
        wanted = event.strip()
        if not (wanted.isascii() and wanted.isdigit() and len(wanted) <= _ID_DIGITS):
            await reply(ctx, embed=embeds.error(t("events.cancel_missing", locale)), ephemeral=True)
            return
        found: Event | None = None
        try:
            # The one database read before a modal (docs/components.md, Modals): bounded, so a
            # slow store answers "busy" instead of holding Discord's three seconds.
            async with asyncio.timeout(_PREFILL_SECONDS):
                found = await store.get(int(wanted))
        except TimeoutError:
            await reply(ctx, embed=embeds.error(t("events.edit_busy", locale)), ephemeral=True)
            return
        if found is None or found.guild_id != ctx.guild.id:
            await reply(ctx, embed=embeds.error(t("events.cancel_missing", locale)), ephemeral=True)
            return
        if not self._may_cancel(found, ctx.author):
            await reply(ctx, embed=embeds.error(t("events.edit_denied", locale)), ephemeral=True)
            return
        if found.status != "open":
            await reply(ctx, embed=embeds.error(t("events.edit_closed", locale)), ephemeral=True)
            return
        # The role parameter (#201): "keep" (or empty), "clear", or an id the command resolves
        # and validates here -- the modal carries the small value and ``apply_edit`` re-checks it.
        wanted_role = role.strip()
        if wanted_role not in ("", _ROLE_KEEP, _ROLE_CLEAR):
            valid = (
                wanted_role.isascii() and wanted_role.isdigit() and len(wanted_role) <= _ID_DIGITS
            )
            found_role = ctx.guild.get_role(int(wanted_role)) if valid else None
            if found_role is None:
                await reply(
                    ctx, embed=embeds.error(t("events.role_missing", locale)), ephemeral=True
                )
                return
            refusal = _role_refusal(ctx.interaction, found_role)
            if refusal is not None:
                await reply(
                    ctx,
                    embed=embeds.error(t(refusal, locale, role=found_role.mention)),
                    ephemeral=True,
                )
                return
            wanted_role = str(found_role.id)
        await ctx.interaction.response.send_modal(
            EditModal(found, locale, role=wanted_role or _ROLE_KEEP)
        )

    @editevent.autocomplete("event")
    async def edit_autocomplete(
        self, interaction: discord.Interaction[Any], current: str
    ) -> list[app_commands.Choice[str]]:
        """Offer the open events this person may edit (the value is the event id)."""
        store = self._store
        if store is None or interaction.guild_id is None:
            return []
        return await _editable_choices(
            store, interaction.guild_id, interaction.user, current.strip().lower()
        )

    @editevent.autocomplete("role")
    async def edit_role_autocomplete(
        self, interaction: discord.Interaction[Any], current: str
    ) -> list[app_commands.Choice[str]]:
        """Offer the role choices of /editevent: keep, clear, or a server role (#201)."""
        guild = interaction.guild
        if guild is None:
            return []
        needle = current.strip().lower()
        choices: list[app_commands.Choice[str]] = [
            choice
            for choice in (
                app_commands.Choice(name="Keep the current role", value=_ROLE_KEEP),
                app_commands.Choice(name="Clear the role", value=_ROLE_CLEAR),
            )
            if not needle or needle in choice.name.lower()
        ]
        choices += [
            app_commands.Choice(name=clip(role.name, 100), value=str(role.id))
            for role in guild.roles
            if not role.managed
            and role.id != guild.default_role.id
            and (not needle or needle in role.name.lower())
        ]
        return choices[:_CHOICES]

    async def apply_edit(
        self,
        interaction: discord.Interaction[Any],
        event_id: int,
        version: int,
        *,
        title: str,
        when: str,
        zone: str,
        description: str,
        lead: str,
        role: str = _ROLE_KEEP,
    ) -> None:
        """Apply the submitted edit form: validate, store, redraw the card, tell the channel.

        The event may have moved on since the form was prefilled: the store refuses a stale
        version, an event that is no longer open is refused as well, and a role the command
        resolved is validated again (#201 -- a stale modal is at worst refused).
        """
        locale = locale_of(interaction)
        store = self._store
        if store is None or interaction.guild_id is None:
            await respond(
                interaction, embed=embeds.error(t("events.unavailable", locale)), ephemeral=True
            )
            return
        await interaction.response.defer()
        try:
            tz = resolve_zone(zone)
        except WhenError as error:
            await respond(interaction, embed=embeds.error(t(error.key, locale)), ephemeral=True)
            return
        now = utcnow()
        try:
            starts_at = parse_when(when, tz, now)
        except WhenError as error:
            await respond(interaction, embed=embeds.error(t(error.key, locale)), ephemeral=True)
            return
        if not title:
            await respond(
                interaction, embed=embeds.error(t("events.title_empty", locale)), ephemeral=True
            )
            return
        try:
            lead_delta = parse_duration(lead)
        except DurationError:
            lead_delta = None
        if lead_delta is None or lead_delta > MAX_LEAD:
            message = t("events.lead_invalid", locale, limit="7d")
            await respond(interaction, embed=embeds.error(message), ephemeral=True)
            return
        old = await store.get(event_id)
        if old is None or old.guild_id != interaction.guild_id:
            await respond(interaction, embed=embeds.error(t("events.gone", locale)), ephemeral=True)
            return
        lead_seconds = int(lead_delta.total_seconds())
        moved = starts_at != old.starts_at
        reschedule = moved or lead_seconds != old.lead_seconds
        # The role change the form carried (#201): "clear" resets the mode to today's behaviour,
        # a new role keeps the mode, and "keep" changes neither.
        guild = interaction.guild
        ping_role_id = old.ping_role_id
        ping_mode = old.ping_mode
        if role == _ROLE_CLEAR:
            ping_role_id, ping_mode = None, "attendees"
        elif role != _ROLE_KEEP:
            wanted = role.strip()
            found_role = (
                guild.get_role(int(wanted))
                if guild is not None and wanted.isascii() and wanted.isdigit()
                else None
            )
            if found_role is None:
                await respond(
                    interaction,
                    embed=embeds.error(t("events.role_missing", locale)),
                    ephemeral=True,
                )
                return
            refusal = _role_refusal(interaction, found_role)
            if refusal is not None:
                await respond(
                    interaction,
                    embed=embeds.error(t(refusal, locale, role=found_role.mention)),
                    ephemeral=True,
                )
                return
            ping_role_id = found_role.id
        try:
            updated = await store.edit(
                event_id,
                version,
                EventChanges(
                    title=title,
                    description=description.strip(),
                    starts_at=starts_at,
                    lead_seconds=lead_seconds,
                    zone=tz.key,
                    ping_role_id=ping_role_id,
                    ping_mode=ping_mode,
                ),
                reschedule,
            )
        except EventConflictError:
            await respond(
                interaction, embed=embeds.error(t("events.edit_conflict", locale)), ephemeral=True
            )
            return
        if updated is None:  # cancelled or started while the form was open
            await respond(
                interaction, embed=embeds.error(t("events.edit_closed", locale)), ephemeral=True
            )
            return
        audit.info(
            "Event edited",
            extra={"event": "events.edited", "changed": _changed_fields(old, updated)},
        )
        await self.refresh_card(updated, buttons=True)
        if moved:
            summary = await store.summary(event_id)
            people = [r.user_id for r in (*summary.going, *summary.maybe)]
            if people:
                await self._notify_moved(updated, old, people)
        saved = plain(clip(updated.title, 60))
        await respond(
            interaction,
            embed=embeds.success(t("events.edited", locale, title=saved)),
            ephemeral=True,
        )

    async def _notify_moved(self, event: Event, old: Event, people: list[int]) -> None:
        """Tell the channel the start moved, pinging those who answered Going or Maybe (#200).

        Sent after the edit is committed and chunked like the reminder; a failure here is logged
        and the edit stands. Discord drops a repeat of a message carrying the same nonce.
        """
        channel = await self._channel(event.channel_id)
        if channel is None:
            log.info("Event %s: no channel to announce the move in", event.id)
            return
        header = t(
            "events.moved",
            event.locale,
            title=plain(clip(event.title, 80)),
            new=f"<t:{_unix(event.starts_at)}:F>",
            was=f"<t:{_unix(old.starts_at)}:F>",
        )
        chunks = _mention_chunks(people)
        for number, chunk in enumerate(chunks[:_REMINDER_MESSAGES]):
            mentions = " ".join(f"<@{user_id}>" for user_id in chunk)
            try:
                await channel.send(
                    f"{header}\n{mentions}" if number == 0 else mentions,
                    allowed_mentions=discord.AllowedMentions(
                        everyone=False,
                        roles=False,
                        users=[discord.Object(id=user_id) for user_id in chunk],
                    ),
                    nonce=f"evedit{event.id}.{event.version}",
                )
            except discord.HTTPException:
                log.info("Event %s: the channel does not take the move notice", event.id)
                return
        if len(chunks) > _REMINDER_MESSAGES:
            log.warning("Event %s: %s people were not pinged about the move", event.id, len(people))

    # -- the scheduled steps ----------------------------------------------------------------------

    async def deliver(self, job: Job) -> None:
        """Run an event's job: remind, then start, then purge.

        Each step is a compare-and-swap on the event's ``job_id`` (:meth:`EventStore.advance`), so a
        job that is delivered twice, or that belongs to an event cancelled meanwhile, does nothing
        the second time. A stage this revision does not know is raised, so the scheduler retries
        until a pod that knows it takes the job (docs/scheduler.md).
        """
        store = self._store
        event_id = job.payload.get("event_id")
        if store is None or not isinstance(event_id, int):
            return
        event = await store.get(event_id)
        if event is None or event.job_id != job.id:
            return  # deleted, cancelled, or this job was already superseded
        stage = job.payload.get("stage")
        if event.status == "open":
            if stage == "remind":
                await self._remind(store, event, job)
                return
            if stage == "start":
                await self._start(store, event, job)
                return
            if stage == "purge":
                await store.drop(event.id, job.id)
                return
            # A stage a newer release enqueued: retry rather than lose it
            raise UnknownStageError(f"event job {job.id} has an unknown stage {stage!r}")
        elif stage == "purge":
            await store.drop(event.id, job.id)
            return
        elif stage in {"remind", "start"}:
            return
        else:
            # A stage a newer release enqueued: retry rather than lose it, a pod that knows the
            # stage picks the job up (docs/scheduler.md).
            raise UnknownStageError(f"event job {job.id} has an unknown stage {stage!r}")

    async def _remind(self, store: EventStore, event: Event, job: Job) -> None:
        """Ping the role and those going or maybe, unless the event is about to start anyway."""
        if utcnow() < event.starts_at:
            summary = await store.summary(event.id)
            people = [rsvp.user_id for rsvp in (*summary.going, *summary.maybe)]
            if people or (event.ping_mode in PING_ROLES and event.ping_role_id is not None):
                await self._announce(event, people, job.id)
        await store.advance(event.id, job.id, event.starts_at, {"stage": "start"})

    async def _start(self, store: EventStore, event: Event, job: Job) -> None:
        """Close the event to answers and take the buttons off its card."""
        await self.refresh_card(replace(event, status="started"))
        await store.advance(
            event.id,
            job.id,
            event.starts_at + PURGE_AFTER,
            {"stage": "purge"},
            status="started",
        )

    def _ping_role(
        self, event: Event, channel: discord.abc.Messageable | None = None
    ) -> discord.Role | None:
        """The role the reminder pings, re-read from the guild cache (#201), or ``None``.

        ``None`` means the attendees are pinged instead: the mode says so, no role was picked, or
        the role was deleted meanwhile (logged). A role that stopped being mentionable is still
        sent: logged when Aha may not Mention Everyone, in which case Discord simply does not
        notify. The host's permission is not re-checked here -- it was checked when the event was
        configured, as with Discord's own scheduled events (docs/runbooks/events.md).
        """
        if event.ping_mode not in PING_ROLES or event.ping_role_id is None:
            return None
        guild = self.bot.get_guild(event.guild_id)
        role = guild.get_role(event.ping_role_id) if guild is not None else None
        if role is None:
            log.info(
                "Event %s: the ping role %s is gone; pinging the attendees instead",
                event.id,
                event.ping_role_id,
            )
            return None
        if not role.mentionable and channel is not None:
            me = guild.me if guild is not None else None  # the role came from this guild
            if (
                me is None
                or not isinstance(channel, (discord.abc.GuildChannel, discord.Thread))
                or not channel.permissions_for(me).mention_everyone
            ):
                log.info(
                    "Event %s: the ping role %s is not mentionable and Aha may not Mention "
                    "Everyone; the ping will not notify",
                    event.id,
                    role.id,
                )
        return role

    async def _announce(self, event: Event, people: list[int], job_id: int) -> None:
        """Post the reminder in the event's channel, pinging the role and/or the people (#201).

        Discord drops a repeat of a message with the same nonce, so a redelivered job does not ping
        twice. A channel the bot can no longer use is logged and skipped: the event goes on.
        """
        channel = await self._channel(event.channel_id)
        if channel is None:
            log.info("Event %s: no channel to remind in", event.id)
            return
        role = self._ping_role(event, channel)
        # ``role`` mode pings the role only; ``both`` pings the role and the people; a role that
        # is gone falls back to the people (``_ping_role`` logged it).
        users = [] if role is not None and event.ping_mode == "role" else people
        if role is None and not users:
            return  # nothing to ping: the role is gone and nobody answered
        role_mention = f"<@&{role.id}>" if role is not None else None
        locale = event.locale
        unix = _unix(event.starts_at)
        card = (
            f"\nhttps://discord.com/channels/{event.guild_id}/{event.channel_id}/{event.message_id}"
            if event.message_id
            else ""
        )
        header = t(
            "events.reminder",
            locale,
            title=plain(clip(event.title, 80)),
            when=f"<t:{unix}:R>",
            card=card,
        )
        chunks = _mention_chunks(users, len(role_mention) + 1 if role_mention else 0)
        allowed_roles = [discord.Object(id=role.id)] if role is not None else False
        for number, chunk in enumerate(chunks[:_REMINDER_MESSAGES]):
            mentions = " ".join(f"<@{user_id}>" for user_id in chunk)
            if number == 0 and role_mention is not None:
                mentions = f"{role_mention} {mentions}".strip()
            try:
                await channel.send(
                    f"{header}\n{mentions}" if number == 0 else mentions,
                    allowed_mentions=discord.AllowedMentions(
                        everyone=False,
                        roles=allowed_roles,
                        users=[discord.Object(id=user_id) for user_id in chunk] or False,
                    ),
                    nonce=f"ev{job_id}.{number}",
                )
            except discord.Forbidden, discord.NotFound:
                log.info("Event %s: the channel does not take the reminder", event.id)
                return
        if len(chunks) > _REMINDER_MESSAGES:
            log.warning("Event %s: %s people were not pinged", event.id, len(users))

    async def _channel(self, channel_id: int) -> discord.abc.Messageable | None:
        """The channel (cached or fetched), or ``None`` when it is gone or cannot hold messages."""
        try:
            channel = self.bot.get_channel(channel_id) or await self.bot.fetch_channel(channel_id)
        except discord.Forbidden, discord.NotFound:
            return None
        return channel if isinstance(channel, discord.abc.Messageable) else None

    # -- the card ---------------------------------------------------------------------------------

    async def refresh_card(self, event: Event, *, buttons: bool = False) -> None:
        """Redraw an event's card from the database. A missing channel or message is not an error.

        ``buttons=False`` removes the buttons (the event was cancelled or has started).
        """
        store = self._store
        if store is None or event.message_id is None:
            return
        try:
            channel = await self._channel(event.channel_id)
            if channel is None:
                return
            message = await channel.fetch_message(event.message_id)
            summary = await store.summary(event.id)
            await message.edit(
                embed=render(event, summary, event.locale),
                view=rsvp_view(event.id, event.locale) if buttons else None,
                allowed_mentions=discord.AllowedMentions.none(),
            )
        except discord.HTTPException as error:
            log.info("Could not update the card of event %s: %s", event.id, error)


async def setup(bot: AhaBot) -> None:
    """Add the cog, register the persistent buttons and, with a scheduler, the job handler."""
    bot.add_dynamic_items(RsvpButton)
    cog = Events(bot)
    await bot.add_cog(cog)
    if bot.scheduler is not None:
        bot.scheduler.register(KIND, cog.deliver)
