"""The privacy rule as a test: every table a migration creates must be in the data inventory."""

from __future__ import annotations

import re
from pathlib import Path

from aha.datainventory import EXEMPT_TABLES, INVENTORY, POLICY, SWEEP_MECHANISMS, TableData
from aha.dbmigrate import load_migrations

PRIVACY = Path(__file__).resolve().parent.parent / "docs" / "privacy.md"

_CREATE_TABLE = re.compile(
    r'CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?(?:\w+\.)?"?([A-Za-z_][A-Za-z0-9_]*)"?',
    re.IGNORECASE,
)


def created_tables(sql: str) -> set[str]:
    """Names of tables created by ``sql`` (comments are ignored)."""
    without_comments = re.sub(r"--[^\n]*", "", sql)
    return {match.lower() for match in _CREATE_TABLE.findall(without_comments)}


def test_every_table_a_migration_creates_is_declared_in_the_inventory() -> None:
    created: set[str] = set()
    for migration in load_migrations():
        created |= created_tables(migration.sql)

    undeclared = created - EXEMPT_TABLES - set(INVENTORY)

    assert not undeclared, (
        f"tables {sorted(undeclared)} are created by a migration but not declared in "
        "aha.datainventory.INVENTORY (who owns the rows, and how long they are kept); see #99"
    )


def test_every_inventory_entry_has_a_table() -> None:
    created: set[str] = set()
    for migration in load_migrations():
        created |= created_tables(migration.sql)

    assert set(INVENTORY) <= created, f"stale inventory entries: {sorted(set(INVENTORY) - created)}"


def test_every_inventory_entry_says_whose_rows_they_are_and_how_long_they_are_kept() -> None:
    for name, entry in INVENTORY.items():
        assert entry.user_column or entry.guild_column, f"{name}: no user or guild column"
        assert entry.retention.strip(), f"{name}: no retention"


def test_the_exempt_tables_are_not_also_inventoried() -> None:
    assert not EXEMPT_TABLES & set(INVENTORY)


def test_the_baseline_creates_no_personal_data_table() -> None:
    assert created_tables(load_migrations()[0].sql) == set()


def test_the_table_name_finder_handles_the_usual_spellings() -> None:
    sql = """
    -- CREATE TABLE commented_out (id int);
    CREATE TABLE reminders (id bigserial PRIMARY KEY);
    create table if not exists "Guild_Settings" (guild_id bigint);
    CREATE TABLE public.shard_stats (shard_id int);
    """

    assert created_tables(sql) == {"reminders", "guild_settings", "shard_stats"}


def test_the_checker_would_catch_an_undeclared_table() -> None:
    created = created_tables("CREATE TABLE secrets (user_id bigint);")

    assert created - EXEMPT_TABLES - set(INVENTORY) == {"secrets"}


def test_an_entry_describes_its_owner_columns() -> None:
    entry = TableData(
        user_column="user_id",
        guild_column="guild_id",
        retention="until delivered",
        purpose="to deliver it",
        policy="until-run",
    )

    assert (entry.user_column, entry.guild_column) == ("user_id", "guild_id")
    assert (entry.purpose, entry.policy, entry.swept_by) == ("to deliver it", "until-run", None)


def test_every_table_with_personal_columns_has_a_deletion_path() -> None:
    """Adding a table to the inventory without teaching ``aha.privacy`` to purge it fails here."""
    from aha.privacy import GUILD_TABLES, USER_TABLES

    with_user = {name for name, entry in INVENTORY.items() if entry.user_column}
    with_guild = {name for name, entry in INVENTORY.items() if entry.guild_column}

    assert with_user <= USER_TABLES, f"no /forgetme purge for {sorted(with_user - USER_TABLES)}"
    assert with_guild <= GUILD_TABLES, f"no guild purge for {sorted(with_guild - GUILD_TABLES)}"
    assert with_user >= USER_TABLES  # and nothing stale is claimed
    assert with_guild >= GUILD_TABLES


def test_every_entry_states_a_purpose_that_privacy_md_gives_as_the_reason() -> None:
    """Policy 15: data is used only for its stated purpose, and the policy says what that is."""
    privacy = PRIVACY.read_text(encoding="utf-8")

    for name, entry in INVENTORY.items():
        assert entry.purpose.strip(), f"{name}: no purpose"
        assert entry.purpose in privacy, (
            f"{name}: purpose {entry.purpose!r} is not the 'Why' of a row in docs/privacy.md"
        )


def test_every_entry_has_a_retention_policy_in_the_closed_vocabulary() -> None:
    for name, entry in INVENTORY.items():
        assert POLICY.fullmatch(entry.policy), f"{name}: policy {entry.policy!r} is not allowed"


def test_a_rolling_policy_names_what_deletes_expired_rows_and_no_other_does() -> None:
    for name, entry in INVENTORY.items():
        if entry.policy.startswith("rolling:"):
            assert entry.swept_by in SWEEP_MECHANISMS, f"{name}: rolling but not swept"
        else:
            assert entry.swept_by is None, f"{name}: swept_by without a rolling policy"


def test_every_table_swept_by_the_retention_sweep_has_a_registered_sweeper() -> None:
    from typing import cast

    from aha.cogs.retention import sweepers
    from aha.db import Database

    registered = set(sweepers(cast(Database, object())))
    declared = {name for name, entry in INVENTORY.items() if entry.swept_by == "retention_sweep"}

    assert registered == declared


def test_the_policy_vocabulary_accepts_and_refuses_the_right_spellings() -> None:
    for good in (
        "rolling:7d",
        "rolling:730d",
        "until-run",
        "until-event+7d",
        "until-guild-gone+30d",
    ):
        assert POLICY.fullmatch(good), good
    for bad in ("", "rolling:0d", "rolling:d", "rolling:7", "7d", "forever", "until-", "Until-run"):
        assert not POLICY.fullmatch(bad), bad
