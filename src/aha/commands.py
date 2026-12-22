"""Project-local command decorators.

``discord.ext.commands.hybrid_command`` is typed to accept ``CommandCallback``,
a ``Union`` of two ``Callable[Concatenate[..., ParamSpec], Coro]`` forms. mypy
cannot solve those type variables when the decorator is applied to a Cog
method, so it collapses the expected parameters to ``Never`` and rejects the
runtime-valid call::

    error: Argument 1 has incompatible type "Callable[[Meta, Context[Bot]], ...]";
    expected "def (Never, Never, /, *Never, **Never) -> ..."  [arg-type]

Applying the decorator through this wrapper fixes it once: the wrapper accepts
any callback and returns the real ``HybridCommand`` type, so no call site — and
no line here — needs a ``# type: ignore``, and every hybrid command in
:mod:`aha.cogs` stays fully type-checked. It is a drop-in replacement for
:func:`discord.ext.commands.hybrid_command`.

:func:`aha.commands.hybrid_group` mirrors :func:`discord.ext.commands.hybrid_group`
for the same reason, and :func:`aha.commands.hybrid_subcommand` mirrors the
``HybridGroup.command()`` shortcut: a group's subcommands are hybrid commands
built through the wrapper above (#197).
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any, TypeVar

from discord.ext import commands
from discord.utils import MISSING

__all__ = ["BotLike", "hybrid_command", "hybrid_group", "hybrid_subcommand"]

#: Either discord.py bot class. ``AutoShardedBot`` is not a ``Bot`` subclass for the type checker,
#: and the cogs work with both, so they annotate their bot parameter with this.

BotLike = commands.Bot | commands.AutoShardedBot

F = TypeVar("F", bound=Callable[..., Any])


def hybrid_command(
    name: Any = MISSING,
    **attrs: Any,
) -> Callable[[F], commands.HybridCommand[Any, ..., Any]]:
    """Return a decorator that turns ``func`` into a hybrid command.

    mypy-safe stand-in for :func:`discord.ext.commands.hybrid_command`. The
    callback's own ``self``/``ctx`` annotations are still checked; only the
    decorator's return type is widened.
    """
    return commands.hybrid_command(name=name, **attrs)


def hybrid_group(
    name: Any = MISSING,
    **attrs: Any,
) -> Callable[[F], commands.HybridGroup[Any, ..., Any]]:
    """Return a decorator that turns ``func`` into a hybrid group.

    A mypy-safe stand-in for :func:`discord.ext.commands.hybrid_group`, for the
    same reason as :func:`aha.commands.hybrid_command`. The group carries the
    ``app_commands`` attributes (``default_permissions``, ``guild_only``) and the
    ``extras`` category, which :mod:`aha.cogs.help` and the docs generator read
    off the group; the subcommands declared through :func:`aha.commands.hybrid_subcommand`
    are hybrid commands themselves (#197).
    """
    return commands.hybrid_group(name=name, **attrs)


def hybrid_subcommand(
    parent: commands.HybridGroup[Any, ..., Any],
    **attrs: Any,
) -> Callable[[F], commands.HybridCommand[Any, ..., Any]]:
    """Return a decorator that turns ``func`` into a hybrid subcommand of ``parent``.

    A mypy-safe stand-in for the ``HybridGroup.command()`` shortcut, for the same
    reason as the wrappers above: the shortcut's callback type collapses to
    ``Never`` on a cog method. It *is* the shortcut at runtime, so the subcommand
    is parented to ``parent`` and added to it exactly as the shortcut would.
    """
    return parent.command(**attrs)
