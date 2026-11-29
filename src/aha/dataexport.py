"""``/mydata``: everything Aha stores about one person, as JSON (#225).

Every store that :func:`aha.privacy.purge_user` deletes from also has an ``export_user`` that
returns the same rows, so a new table cannot be forgotten in one and not the other:
:data:`EXPORTERS` lists the stores and a test compares the tables they cover with
:data:`aha.privacy.USER_TABLES`.

The document is grouped by table and then by server (``"none"`` for rows that belong to no server,
such as a direct-message subscription). It is built in memory, never written to disk or logged,
and split into several documents when it would not fit in one Discord attachment.
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any, Protocol

from aha.eventstore import EventStore
from aha.exportstore import ExportStore
from aha.guildsettings_store import GuildSettingsStore
from aha.jobstore import JobStore
from aha.modcasestore import ModCaseStore
from aha.queuestore import QueueStore
from aha.showstore import ShowStore
from aha.summarize_store import UsageStore

__all__ = [
    "EXPORTERS",
    "NO_SERVER",
    "SCHEMA_VERSION",
    "Export",
    "collect",
    "render",
]

#: Version of the document layout (documented in docs/privacy.md); bump it when the shape changes.
SCHEMA_VERSION = 1

#: Key for rows that belong to no server.
NO_SERVER = "none"

#: How a document is written: readable, with real characters, in UTF-8 (the attachment's bytes).
_JSON: dict[str, Any] = {"indent": 2, "ensure_ascii": False}
_ENCODING = "utf-8"

#: Part numbers are measured at this width, so a document never grows past the limit when its real
#: ``part`` and ``parts`` are written.
_WIDEST_PART = 99_999

#: Whole numbers above this lose precision in JavaScript, so they are written as strings (a Discord
#: id is 18 or 19 digits).
_SAFE_INTEGER = 2**53

#: Every store with a user table, in the order the tables appear in the file.
EXPORTERS: tuple[type[Any], ...] = (
    JobStore,
    GuildSettingsStore,
    UsageStore,
    ShowStore,
    QueueStore,
    EventStore,
    ExportStore,
    ModCaseStore,
)


class _Exporter(Protocol):
    async def export_user(self, user_id: int) -> dict[str, list[dict[str, Any]]]:
        """The user's rows, by table."""


@dataclass(frozen=True, slots=True)
class Export:
    """What was found: ``tables`` maps a table to its rows, each row a plain ``dict``."""

    tables: dict[str, list[dict[str, Any]]]

    @property
    def rows(self) -> int:
        """How many rows there are in all."""
        return sum(len(rows) for rows in self.tables.values())

    @property
    def servers(self) -> int:
        """How many different servers the rows belong to."""
        return len(
            {
                row["guild_id"]
                for rows in self.tables.values()
                for row in rows
                if row.get("guild_id")
            }
        )


async def collect(exporters: Sequence[_Exporter], user_id: int) -> Export:
    """Ask every store for the user's rows."""
    tables: dict[str, list[dict[str, Any]]] = {}
    for exporter in exporters:
        for table, rows in (await exporter.export_user(user_id)).items():
            tables.setdefault(table, []).extend(rows)
    return Export(tables)


def _plain(value: Any) -> Any:
    """``value`` as something JSON can hold (times as ISO 8601, big ids as strings)."""
    if isinstance(value, datetime | date):
        return value.isoformat()
    if isinstance(value, bool):
        return value
    if isinstance(value, int) and abs(value) > _SAFE_INTEGER:
        return str(value)
    if isinstance(value, dict):
        return {str(key): _plain(item) for key, item in value.items()}
    if isinstance(value, list | tuple):
        return [_plain(item) for item in value]
    return value


#: One row with the table it belongs to and the server it is filed under.
_Item = tuple[str, str, dict[str, Any]]


def _items(export: Export) -> list[_Item]:
    """Every row, JSON-safe, with its table and its server key."""
    items: list[_Item] = []
    for table, rows in export.tables.items():
        for row in rows:
            plain = _plain(row)
            server = str(plain["guild_id"]) if plain.get("guild_id") else NO_SERVER
            items.append((table, server, plain))
    return items


def _document(
    items: Sequence[_Item],
    subject: dict[str, int],
    generated_at: datetime,
    part: tuple[int, int] | None,
) -> bytes:
    """One document holding ``items`` (grouped by table, then server), as UTF-8 JSON."""
    tables: dict[str, dict[str, list[dict[str, Any]]]] = {}
    for table, server, row in items:
        tables.setdefault(table, {}).setdefault(server, []).append(row)
    document: dict[str, Any] = {
        "schema": SCHEMA_VERSION,
        "generated_at": generated_at.isoformat(),
        **{name: str(value) for name, value in subject.items()},
    }
    if part is not None:
        document["part"], document["parts"] = part
    document["tables"] = tables
    return json.dumps(document, **_JSON).encode(_ENCODING)


def _pack(
    items: Sequence[_Item], subject: dict[str, int], generated_at: datetime, limit: int
) -> list[Sequence[_Item]]:
    """Split ``items`` in halves until each half's real encoded document fits ``limit``.

    Measured on the document that will be sent (nesting, indentation, UTF-8 and the widest part
    numbers included), never estimated. One row that is alone stays alone: the rows are short text
    fields of a few hundred characters, far below any attachment limit.
    """
    widest = (_WIDEST_PART, _WIDEST_PART)
    if len(items) <= 1 or len(_document(items, subject, generated_at, widest)) <= limit:
        return [items]
    middle = len(items) // 2
    return _pack(items[:middle], subject, generated_at, limit) + _pack(
        items[middle:], subject, generated_at, limit
    )


def render(export: Export, generated_at: datetime, limit: int, **subject: int) -> list[bytes]:
    """UTF-8 JSON documents, none larger than ``limit`` bytes (one unless the data is large).

    ``subject`` names whose data it is, as one header field each (``user_id=7``, ``guild_id=9``).
    """
    groups = _pack(_items(export), subject, generated_at, limit)
    if len(groups) == 1:
        return [_document(groups[0], subject, generated_at, None)]
    return [
        _document(group, subject, generated_at, (number, len(groups)))
        for number, group in enumerate(groups, start=1)
    ]
