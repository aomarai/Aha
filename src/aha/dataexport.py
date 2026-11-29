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
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any, Protocol

from aha.eventstore import EventStore
from aha.exportstore import ExportStore
from aha.guildsettings_store import GuildSettingsStore
from aha.jobstore import JobStore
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

#: Room kept for the document's own header and the closing braces of each part.
_HEADROOM = 2048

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


def _rows(export: Export) -> Iterator[tuple[str, str, dict[str, Any], int]]:
    """Every row with its table, its server key and its encoded size."""
    for table, rows in export.tables.items():
        for row in rows:
            plain = _plain(row)
            server = str(plain["guild_id"]) if plain.get("guild_id") else NO_SERVER
            yield table, server, plain, len(json.dumps(plain, indent=2, ensure_ascii=False)) + 16


def render(export: Export, user_id: int, generated_at: datetime, limit: int) -> list[bytes]:
    """UTF-8 JSON documents, none larger than ``limit`` bytes (one unless the data is large).

    A single row larger than the limit still gets a document of its own: the rows are short text
    fields of a few hundred characters, far below any attachment limit.
    """
    budget = max(limit - _HEADROOM, 1)
    parts: list[dict[str, dict[str, list[dict[str, Any]]]]] = [{}]
    used = 0
    for table, server, row, size in _rows(export):
        if used and used + size > budget:
            parts.append({})
            used = 0
        parts[-1].setdefault(table, {}).setdefault(server, []).append(row)
        used += size
    documents: list[bytes] = []
    for number, tables in enumerate(parts, start=1):
        document: dict[str, Any] = {
            "schema": SCHEMA_VERSION,
            "generated_at": generated_at.isoformat(),
            "user_id": str(user_id),
        }
        if len(parts) > 1:
            document["part"] = number
            document["parts"] = len(parts)
        document["tables"] = tables
        documents.append(json.dumps(document, indent=2, ensure_ascii=False).encode("utf-8"))
    return documents
