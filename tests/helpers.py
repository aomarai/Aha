"""Shared stubs and cast helpers for the offline test suite.

Discord objects are replaced with minimal fakes that record what the code under
test does to them, so tests can assert on exact replies and arguments. The
``as_*`` helpers narrow a stub to the real type the code expects, keeping mypy
strict happy without ``# type: ignore``.
"""

from __future__ import annotations

from typing import Any, cast

import discord
from discord import app_commands
from discord.ext import commands

from aha.bot import AhaBot
from aha.commands import BotLike, hybrid_group, hybrid_subcommand
from aha.config import Settings

__all__ = [
    "FakeClock",
    "Named",
    "SampleGroup",
    "StubBot",
    "StubContext",
    "StubInteraction",
    "as_bot",
    "as_context",
    "as_interaction",
    "as_tree_interaction",
    "assert_no_mentions",
    "assert_reply",
    "http_error",
    "sample_bot",
    "stub_command",
]


def assert_no_mentions(allowed: discord.AllowedMentions) -> None:
    """Assert every mention type is disabled."""
    assert allowed.everyone is False
    assert allowed.users is False
    assert allowed.roles is False
    assert allowed.replied_user is False


def assert_reply(
    replies: list[tuple[str | None, dict[str, Any]]],
    content: str | None,
    **kwargs: Any,
) -> None:
    """Assert a single recorded reply has ``content``, ``kwargs``, and no mentions."""
    ((actual_content, actual_kwargs),) = replies
    assert actual_content == content
    assert {key: value for key, value in actual_kwargs.items() if key != "allowed_mentions"} == (
        kwargs
    )
    assert_no_mentions(actual_kwargs["allowed_mentions"])


class FakeClock:
    """Deterministic monotonic clock for limiter tests."""

    def __init__(self, now: float = 100.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


class Named:
    """Bag of attributes: ``Named(id=1)`` behaves like a tiny Discord object."""

    def __init__(self, **attrs: Any) -> None:
        self.__dict__.update(attrs)


class StubBot:
    """Stand-in exposing only what the cogs under test use."""

    def __init__(self, cmds: list[Any] | None = None, latency: float = 0.0) -> None:
        self.cmds = cmds or []
        self.latency = latency
        self.added_cogs: list[commands.Cog] = []
        self.dynamic_items: list[Any] = []

    def walk_commands(self) -> list[Any]:
        return self.cmds

    async def add_cog(self, cog: commands.Cog) -> None:
        self.added_cogs.append(cog)

    def add_dynamic_items(self, *items: Any) -> None:
        self.dynamic_items.extend(items)


class StubContext:
    """Records replies instead of talking to Discord.

    Ids: command ``ping``, guild 11, channel 22, author 33. Set ``fail_with`` to
    make every ``reply`` raise; set ``reject_embeds`` to make only embed-only
    replies raise, as in a channel without embed permission.
    """

    def __init__(
        self, *, command: bool = True, guild: bool = True, reject_embeds: bool = False
    ) -> None:
        self.command = Named(qualified_name="ping") if command else None
        self.guild = Named(id=11, shard_id=2) if guild else None
        self.channel = Named(id=22)
        self.author = Named(id=33)
        self.message = Named(id=44)
        #: Set by tests that need ``ctx.bot`` (for example ``is_owner``).
        self.bot: Any = None
        #: Parsed command arguments, as ``Context.kwargs`` holds them.
        self.kwargs: dict[str, Any] = {}
        #: Cached permissions as read by ``commands.has_permissions``.
        self.permissions = discord.Permissions.none()
        #: ``None`` for message contexts; set it to model a hybrid slash invocation.
        self.interaction: Any = None
        #: ``ephemeral`` flags passed to :meth:`defer`.
        self.deferred: list[bool] = []
        self.replies: list[tuple[str | None, dict[str, Any]]] = []
        self.fail_with: Exception | None = None
        self.reject_embeds = reject_embeds

    async def reply(self, content: str | None = None, **kwargs: Any) -> None:
        if self.fail_with is not None:
            raise self.fail_with
        if self.reject_embeds and content is None:
            raise http_error()
        self.replies.append((content, kwargs))

    async def defer(self, *, ephemeral: bool = False) -> None:
        self.deferred.append(ephemeral)


class StubInteraction:
    """Records responses, followups and edits.

    ``sent`` holds ``(kind, content, kwargs)`` for ``response.send_message``
    (``"response"``) and ``followup.send`` (``"followup"``); ``edited`` holds the
    kwargs of each ``response.edit_message``. Ids: command ``ping``, guild 11,
    channel 22, user ``user_id`` (default 33).
    """

    def __init__(
        self,
        *,
        done: bool = False,
        command: bool = True,
        user_id: int = 33,
        guild: bool = True,
        guild_cached: bool = True,
    ) -> None:
        self.command = Named(qualified_name="ping") if command else None
        self.id = 777
        self.client: Any = Named(shard_count=4)
        self.guild = Named(id=11, shard_id=2) if guild and guild_cached else None
        self.guild_id = 11 if guild else None
        self.channel_id = 22
        self.user = Named(id=user_id)
        #: Discord's ``locale`` / ``guild_locale``; ``None`` models "not sent".
        self.locale: discord.Locale | None = None
        self.guild_locale: discord.Locale | None = None
        self.sent: list[tuple[str, str | None, dict[str, Any]]] = []
        self.edited: list[dict[str, Any]] = []
        #: ``ephemeral`` flags passed to ``response.defer``.
        self.deferred: list[bool] = []
        #: ``thinking`` flags passed to ``response.defer`` (the "is thinking…" placeholder).
        self.thinking: list[bool] = []
        outer = self

        class _Response:
            def is_done(self) -> bool:
                return done

            async def send_message(self, content: str | None, **kwargs: Any) -> None:
                outer.sent.append(("response", content, kwargs))

            async def edit_message(self, **kwargs: Any) -> None:
                outer.edited.append(kwargs)

            async def defer(self, *, ephemeral: bool = False, thinking: bool = False) -> None:
                outer.deferred.append(ephemeral)
                outer.thinking.append(thinking)

        class _Followup:
            async def send(self, content: str | None = None, **kwargs: Any) -> None:
                outer.sent.append(("followup", content, kwargs))

        self.response = _Response()
        self.followup = _Followup()


def stub_command(
    name: str, description: str = "", hidden: bool = False, category: str | None = None
) -> Any:
    """Return a fake ``commands.Command`` as yielded by ``walk_commands``."""
    extras = {} if category is None else {"category": category}
    return Named(qualified_name=name, description=description, hidden=hidden, extras=extras)


class SampleGroup(commands.Cog):
    """A sample hybrid group for the group-support fixtures (#197).

    One group with two subcommands, declared through :func:`aha.commands.hybrid_subcommand`
    (the mypy-safe ``.command()`` shortcut): the group carries the ``/help`` category and
    the ``app_commands`` attributes the subcommands inherit, so the help, docs, i18n and
    cmdsync tests all render the same cog.
    """

    def __init__(self, bot: BotLike) -> None:
        self.bot = bot

    @hybrid_group(
        name="announce",
        description="Post the server's announcements.",
        extras={"category": "Info"},
    )
    @app_commands.guild_only()
    @app_commands.default_permissions(manage_messages=True)
    async def announce(self, ctx: commands.Context[commands.Bot]) -> None:
        """The group's text-side callback; app commands invoke the subcommands, not this."""

    @hybrid_subcommand(announce, name="create", description="Create an announcement.")
    @app_commands.describe(text="The announcement to post.")
    async def create(self, ctx: commands.Context[commands.Bot], text: str) -> None:
        """Post one announcement."""

    @hybrid_subcommand(announce, name="list", description="List recent announcements.")
    async def list_announcements(self, ctx: commands.Context[commands.Bot]) -> None:
        """List the recent announcements."""


async def sample_bot() -> AhaBot:
    """An ``AhaBot`` with only :class:`SampleGroup` loaded, for the group fixtures (#197)."""
    bot = AhaBot(Settings(token="test-token"))
    await bot.add_cog(SampleGroup(bot))
    return bot


def as_bot(stub: StubBot) -> commands.Bot:
    return cast("commands.Bot", stub)


def as_context(stub: StubContext) -> commands.Context[commands.Bot]:
    return cast("commands.Context[commands.Bot]", stub)


def as_interaction(stub: StubInteraction) -> discord.Interaction:
    return cast("discord.Interaction", stub)


def as_tree_interaction(stub: StubInteraction) -> discord.Interaction[AhaBot]:
    return cast("discord.Interaction[AhaBot]", stub)


def http_error() -> discord.HTTPException:
    """Build a real ``HTTPException`` without a live response object."""
    return discord.HTTPException(cast("Any", Named(status=500, reason="boom")), "boom")


class FakeQueueStore:
    """An in-memory stand-in for :class:`aha.queuestore.QueueStore` with the same semantics.

    Ids grow, the lowest id of a guild is the head, finishing and removing are by id, and ``add``
    raises ``QueueFullError`` at the limit.
    """

    def __init__(self) -> None:
        from aha.queuestore import QueueEntry

        self._entry = QueueEntry
        self.rows: list[Any] = []
        self.next_id = 1
        self.calls: list[tuple[Any, ...]] = []

    async def add(
        self,
        guild_id: int,
        *,
        video_id: str,
        title: str,
        length_ms: int,
        requester_id: int,
        limit: int,
    ) -> Any:
        from aha.queuestore import QueueFullError

        self.calls.append(("add", guild_id, video_id, title, length_ms, requester_id, limit))
        if sum(1 for row in self.rows if row.guild_id == guild_id) >= limit:
            raise QueueFullError(f"{limit} tracks")
        row = self._entry(self.next_id, guild_id, video_id, title, length_ms, requester_id)
        self.next_id += 1
        self.rows.append(row)
        return row

    async def entries(self, guild_id: int, limit: int) -> list[Any]:
        self.calls.append(("entries", guild_id, limit))
        return [row for row in self.rows if row.guild_id == guild_id][:limit]

    async def head(self, guild_id: int) -> Any:
        found = await self.entries(guild_id, 1)
        return found[0] if found else None

    async def count(self, guild_id: int) -> int:
        return sum(1 for row in self.rows if row.guild_id == guild_id)

    async def finish(self, guild_id: int, entry_id: int) -> bool:
        self.calls.append(("finish", guild_id, entry_id))
        return (await self.remove(guild_id, entry_id)) is not None

    async def remove(self, guild_id: int, entry_id: int) -> Any:
        for row in self.rows:
            if row.guild_id == guild_id and row.id == entry_id:
                self.rows.remove(row)
                return row
        return None

    async def clear(self, guild_id: int) -> int:
        self.calls.append(("clear", guild_id))
        before = len(self.rows)
        self.rows = [row for row in self.rows if row.guild_id != guild_id]
        return before - len(self.rows)
