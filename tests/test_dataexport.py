"""The ``/mydata`` document: grouping, JSON-safe values and splitting (#225)."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, date, datetime
from typing import Any, cast

from aha import dataexport
from aha.dataexport import EXPORTERS, NO_SERVER, SCHEMA_VERSION, Export, collect, render
from aha.privacy import USER_TABLES

NOW = datetime(2030, 1, 2, 3, 4, 5, tzinfo=UTC)
BIG = 1_234_567_890_123_456_789  # a Discord id: too large for a JavaScript number


def _document(export: Export, limit: int = 1_000_000) -> dict[str, Any]:
    (document,) = render(export, NOW, limit, user_id=BIG)
    return cast("dict[str, Any]", json.loads(document))


def test_every_user_table_has_exactly_one_exporting_store() -> None:
    covered = [table for store in EXPORTERS for table in store.EXPORTS]

    assert sorted(covered) == sorted(USER_TABLES)  # none missing, none exported twice


def test_the_header_names_the_layout_the_moment_and_the_person() -> None:
    document = _document(Export({}))

    assert document == {
        "schema": SCHEMA_VERSION,
        "generated_at": "2030-01-02T03:04:05+00:00",
        "user_id": str(BIG),
        "tables": {},
    }
    assert SCHEMA_VERSION == 1


def test_rows_are_grouped_by_table_then_by_server_with_none_for_no_server() -> None:
    export = Export(
        {
            "show_subscriptions": [
                {"show_name": "A", "guild_id": 5},
                {"show_name": "B", "guild_id": None},
                {"show_name": "C"},
                {"show_name": "D", "guild_id": 5},
            ],
            "summarize_usage": [{"used": 1}],
        }
    )

    tables = _document(export)["tables"]

    assert tables == {
        "show_subscriptions": {
            "5": [{"show_name": "A", "guild_id": 5}, {"show_name": "D", "guild_id": 5}],
            NO_SERVER: [{"show_name": "B", "guild_id": None}, {"show_name": "C"}],
        },
        "summarize_usage": {NO_SERVER: [{"used": 1}]},
    }


def test_times_become_iso_text_and_ids_beyond_javascript_precision_become_strings() -> None:
    export = Export(
        {
            "t": [
                {
                    "guild_id": BIG,
                    "when": NOW,
                    "day": date(2030, 1, 2),
                    "small": 2**53,
                    "big": 2**53 + 1,
                    "negative": -(2**53) - 1,
                    "flag": True,
                    "nested": {"id": BIG, "items": [BIG, "x", (1, 2)]},
                    "text": "Grüße ✓",
                    "nothing": None,
                }
            ]
        }
    )

    (row,) = _document(export)["tables"]["t"][str(BIG)]

    assert row == {
        "guild_id": str(BIG),
        "when": "2030-01-02T03:04:05+00:00",
        "day": "2030-01-02",
        "small": 2**53,
        "big": str(2**53 + 1),
        "negative": str(-(2**53) - 1),
        "flag": True,
        "nested": {"id": str(BIG), "items": [str(BIG), "x", [1, 2]]},
        "text": "Grüße ✓",
        "nothing": None,
    }


def test_text_is_written_as_utf8_not_escaped() -> None:
    (document,) = render(Export({"t": [{"text": "Grüße"}]}), NOW, 100_000, user_id=1)

    assert "Grüße".encode() in document


def test_counts_cover_every_row_and_each_server_once() -> None:
    export = Export(
        {
            "a": [{"guild_id": 1}, {"guild_id": 2}, {"guild_id": 1}, {"guild_id": None}, {}],
            "b": [{"guild_id": 2}, {"guild_id": 3}],
        }
    )

    assert (export.rows, export.servers) == (7, 3)
    assert (Export({}).rows, Export({}).servers) == (0, 0)


def test_a_large_export_is_split_into_documents_that_each_fit_and_together_hold_everything() -> (
    None
):
    rows = [{"guild_id": 1 + n % 2, "n": n, "text": "x" * 200} for n in range(60)]
    export = Export({"t": rows})
    limit = 6000

    documents = render(export, NOW, limit, user_id=7)

    assert len(documents) > 1
    assert all(len(document) <= limit for document in documents)
    parsed = [json.loads(document) for document in documents]
    assert [d["part"] for d in parsed] == list(range(1, len(documents) + 1))
    assert {d["parts"] for d in parsed} == {len(documents)}
    assert {(d["schema"], d["user_id"]) for d in parsed} == {(1, "7")}
    found = sorted(row["n"] for d in parsed for rows_ in d["tables"]["t"].values() for row in rows_)
    assert found == list(range(60))  # nothing lost, nothing twice


def test_a_single_document_has_no_part_numbers() -> None:
    document = _document(Export({"t": [{"n": 1}]}))

    assert "part" not in document and "parts" not in document


def test_a_row_bigger_than_the_limit_still_gets_its_own_document() -> None:
    export = Export({"t": [{"text": "y" * 500}, {"text": "z" * 500}]})

    documents = render(export, NOW, 100, user_id=1)

    assert len(documents) == 2
    assert all(json.loads(document)["tables"]["t"] for document in documents)


def test_an_empty_export_is_still_one_valid_document() -> None:
    assert len(render(Export({}), NOW, 100, user_id=1)) == 1


def test_collect_merges_what_every_store_returns() -> None:
    class One:
        async def export_user(self, user_id: int) -> dict[str, list[dict[str, Any]]]:
            return {"a": [{"u": user_id}], "b": []}

    class Two:
        async def export_user(self, user_id: int) -> dict[str, list[dict[str, Any]]]:
            return {"a": [{"u": user_id + 1}], "c": [{"x": 1}]}

    export = asyncio.run(collect([One(), Two()], 5))

    assert export.tables == {"a": [{"u": 5}, {"u": 6}], "b": [], "c": [{"x": 1}]}


def test_the_module_lists_what_it_exports() -> None:
    assert set(dataexport.__all__) == {
        "EXPORTERS",
        "NO_SERVER",
        "SCHEMA_VERSION",
        "Export",
        "collect",
        "render",
    }


def test_every_part_fits_the_limit_when_measured_as_the_real_utf8_document() -> None:
    """Rows nest four levels deep and non-ASCII text is several bytes per character: the limit
    must hold for the bytes that are sent, however many small rows there are."""
    rows = [
        {"guild_id": 1 + n % 3, "id": n, "title": "Größe ✓ " * 3, "note": "x" * 40}
        for n in range(3000)
    ]
    limit = 100_000

    documents = render(Export({"voice_queue": rows}), NOW, limit, user_id=7)

    assert len(documents) > 3
    assert all(len(document) <= limit for document in documents)  # bytes, not characters
    parsed = [json.loads(document) for document in documents]
    assert [d["part"] for d in parsed] == list(range(1, len(documents) + 1))
    ids = [r["id"] for d in parsed for rs in d["tables"]["voice_queue"].values() for r in rs]
    assert sorted(ids) == list(range(3000))


def test_the_parts_keep_the_order_of_the_rows() -> None:
    rows = [{"id": n, "text": "y" * 100} for n in range(200)]

    documents = render(Export({"t": rows}), NOW, 5000, user_id=7)

    ids = [
        r["id"] for document in documents for r in json.loads(document)["tables"]["t"][NO_SERVER]
    ]
    assert ids == list(range(200))
