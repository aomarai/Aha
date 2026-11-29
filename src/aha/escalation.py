"""Escalation rules (#235): what an admin types, what is stored and how it is shown back.

One rule per line, ``<active warnings> -> <action> [length]``, for example ``3 -> timeout 1h``,
``5 -> kick`` or ``7 -> ban 7d``. At most five rules, thresholds strictly increasing, a timeout
needs a length within Discord's limits, a ban may have one (otherwise it is permanent), a kick
has none. :func:`parse_rules` is pure: the modal in ``cogs/config.py`` only asks for text and
stores the result.
"""

from __future__ import annotations

import re

from aha.durations import DurationError, parse_duration
from aha.modcasestore import ESCALATION_ACTIONS, MAX_RULES, EscalationRule
from aha.moderation import BAN_MAX, TIMEOUT_MAX, TIMEOUT_MIN
from aha.modlog import format_length

__all__ = ["RulesError", "format_rules", "parse_rules"]

_LINE = re.compile(r"(\d{1,2})\s*(?:→|->|=>)\s*([a-z]+)(?:\s+(.+))?", re.IGNORECASE)


class RulesError(ValueError):
    """The text is not a valid set of rules; ``key`` is the catalogue message, ``line`` where."""

    def __init__(self, key: str, line: int = 0) -> None:
        super().__init__(key)
        self.key = key
        self.line = line


def parse_rules(text: str) -> list[EscalationRule]:
    """The rules in ``text`` (empty text means none); raises :class:`RulesError` otherwise."""
    lines = [
        (number, raw.strip()) for number, raw in enumerate(text.splitlines(), 1) if raw.strip()
    ]
    if len(lines) > MAX_RULES:
        raise RulesError("config.esc.too_many")
    rules: list[EscalationRule] = []
    for number, line in lines:
        match = _LINE.fullmatch(line)
        if match is None:
            raise RulesError("config.esc.bad_line", number)
        threshold, action, length = int(match[1]), match[2].lower(), match[3]
        if threshold < 1:
            raise RulesError("config.esc.bad_line", number)
        if action not in ESCALATION_ACTIONS:
            raise RulesError("config.esc.bad_action", number)
        if rules and threshold <= rules[-1].threshold:
            raise RulesError("config.esc.not_increasing", number)
        rules.append(EscalationRule(threshold, action, _duration(action, length, number)))
    return rules


def _duration(action: str, length: str | None, line: int) -> int | None:
    if action == "kick":
        if length is not None:
            raise RulesError("config.esc.kick_length", line)
        return None
    if length is None:
        if action == "timeout":
            raise RulesError("config.esc.timeout_length", line)
        return None  # a permanent ban
    try:
        seconds = parse_duration(length)
    except DurationError:
        raise RulesError("config.esc.bad_length", line) from None
    limit = TIMEOUT_MAX if action == "timeout" else BAN_MAX
    if not TIMEOUT_MIN <= seconds <= limit:
        raise RulesError("config.esc.bad_length", line)
    return int(seconds.total_seconds())


def format_rules(rules: list[EscalationRule]) -> str:
    """The rules back as the text that parses to them."""
    return "\n".join(
        f"{rule.threshold} → {rule.action}"
        + (f" {format_length(rule.duration_s)}" if rule.duration_s else "")
        for rule in rules
    )
