"""Offline tests for /forgetme, its confirm button and the purge helper."""

from __future__ import annotations

import asyncio
import re
from datetime import UTC, datetime
from typing import Any, cast

import discord
import pytest

from aha.cogs import forget as forget_module
from aha.cogs.forget import CONFIRM_WINDOW, Forget, ForgetButton, fingerprint
from aha.cogs.forget import setup as forget_setup
from aha.privacy import GUILD_TABLES, USER_TABLES, UserPurge, purge_user
from tests.helpers import Named, StubContext, StubInteraction, as_context, as_interaction

NOW = 1_900_000_000.0


@pytest.fixture(autouse=True)
def frozen_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(forget_module, "now", lambda: NOW)


class FakeCases:
    """The moderation case store: how many rows a purge touches and which bans are running."""

    def __init__(self, count: int = 0) -> None:
        self.count = count
        self.users: list[int] = []
        self.bans: list[tuple[int, datetime]] = []
        self.dbs: list[Any] = []
        self.asked: list[int] = []

    async def purge_user(self, user_id: int) -> int:
        self.users.append(user_id)
        return self.count

    async def active_temporary_bans(
        self, user_id: int, now: datetime
    ) -> list[tuple[int, datetime]]:
        self.asked.append(user_id)
        assert now.tzinfo is UTC
        return self.bans


@pytest.fixture(autouse=True)
def cases(monkeypatch: pytest.MonkeyPatch) -> FakeCases:
    store = FakeCases()

    def make(db: Any) -> FakeCases:
        store.dbs.append(db)
        return store

    monkeypatch.setattr(forget_module, "ModCaseStore", make)
    return store


class FakeBot:
    def __init__(self, db: Any = None) -> None:
        self.db = db
        self.cogs: list[Any] = []
        self.items: list[Any] = []
        self.guilds: dict[int, Any] = {}

    def get_guild(self, guild_id: int) -> Any:
        return self.guilds.get(guild_id)

    async def add_cog(self, cog: Any) -> None:
        self.cogs.append(cog)

    def add_dynamic_items(self, *items: Any) -> None:
        self.items.extend(items)


class FakeJobs:
    def __init__(self, count: int = 3) -> None:
        self.count = count
        self.users: list[int] = []

    async def purge_user(self, user_id: int) -> int:
        self.users.append(user_id)
        return self.count


class FakeUsage:
    def __init__(self, count: int = 5) -> None:
        self.count = count
        self.users: list[int] = []

    async def purge_user(self, user_id: int) -> int:
        self.users.append(user_id)
        return self.count


class FakeShows:
    def __init__(self, count: int = 4) -> None:
        self.count = count
        self.users: list[int] = []

    async def purge_user(self, user_id: int) -> int:
        self.users.append(user_id)
        return self.count


class FakeQueue:
    def __init__(self, count: int = 7) -> None:
        self.count = count
        self.users: list[int] = []

    async def purge_user(self, user_id: int) -> int:
        self.users.append(user_id)
        return self.count


class FakeEvents:
    def __init__(self, count: int = 3) -> None:
        self.count = count
        self.users: list[int] = []

    async def purge_user(self, user_id: int) -> int:
        self.users.append(user_id)
        return self.count


class FakeExports:
    def __init__(self, count: int = 1) -> None:
        self.count = count
        self.users: list[int] = []

    async def purge_user(self, user_id: int) -> int:
        self.users.append(user_id)
        return self.count


class FakeSettings:
    def __init__(self, count: int = 2) -> None:
        self.count = count
        self.users: list[int] = []

    async def anonymise_user(self, user_id: int) -> int:
        self.users.append(user_id)
        return self.count


def test_purge_user_clears_every_store_and_reports_the_counts() -> None:
    jobs, settings, usage, shows = FakeJobs(3), FakeSettings(2), FakeUsage(5), FakeShows(4)
    queue, events, exports = FakeQueue(7), FakeEvents(6), FakeExports(1)
    moderation = FakeCases(8)

    result = asyncio.run(
        purge_user(jobs, settings, usage, shows, queue, events, exports, moderation, 33)
    )

    assert result == UserPurge(
        jobs=3, settings=2, usage=5, shows=4, tracks=7, events=6, exports=1, cases=8
    )
    stores = (jobs, settings, usage, shows, queue, events, exports, moderation)
    assert [store.users for store in stores] == [[33]] * 8


def test_subscriptions_are_purged_last_so_a_racing_watch_is_still_removed() -> None:
    calls: list[str] = []

    class Ordered:
        def __init__(self, name: str) -> None:
            self.name = name

        async def purge_user(self, user_id: int) -> int:
            calls.append(self.name)
            return 0

        async def anonymise_user(self, user_id: int) -> int:
            calls.append(self.name)
            return 0

    asyncio.run(
        purge_user(
            Ordered("jobs"),
            Ordered("settings"),
            Ordered("usage"),
            Ordered("shows"),
            Ordered("queue"),
            Ordered("events"),
            Ordered("exports"),
            Ordered("cases"),
            1,
        )
    )

    assert calls.index("jobs") < calls.index("shows")  # the job purge leaves their jobs to them


def test_the_purge_covers_the_tables_the_inventory_declares() -> None:
    assert {
        "scheduled_jobs",
        "guild_settings",
        "summarize_usage",
        "show_subscriptions",
        "voice_queue",
        "events",
        "event_rsvps",
        "data_exports",
        "mod_cases",
        "mod_pending",
    } == USER_TABLES
    assert {
        "scheduled_jobs",
        "guild_settings",
        "show_subscriptions",
        "voice_queue",
        "events",
        "mod_cases",
        "mod_case_counters",
        "mod_pending",
        "mod_escalation_rules",
    } == GUILD_TABLES


# ----------------------------------------------------------------------------- command


def run(cog: Forget, ctx: StubContext) -> None:
    asyncio.run(cast("Any", cog.forgetme.callback)(cog, as_context(ctx)))


def test_the_command_asks_for_confirmation_privately_with_an_expiring_button() -> None:
    cog = Forget(cast("Any", FakeBot(db=Named())))
    ctx = StubContext()

    run(cog, ctx)

    ((_, kwargs),) = ctx.replies
    assert kwargs["ephemeral"] is True
    embed = kwargs["embed"]
    assert embed.title == "Delete your data?"
    assert "permanently deletes your pending reminders" in embed.description
    assert "within 5 minutes" in embed.description
    (button,) = kwargs["view"].children
    assert button.custom_id == f"aha:forget:33:{int(NOW) + CONFIRM_WINDOW}"
    assert button.item.label == "Delete my data"
    assert button.item.style == discord.ButtonStyle.danger
    assert kwargs["view"].timeout is None  # persistent: survives restarts


def test_without_a_database_there_is_nothing_to_delete() -> None:
    cog = Forget(cast("Any", FakeBot(db=None)))
    ctx = StubContext()

    run(cog, ctx)

    ((_, kwargs),) = ctx.replies
    assert kwargs["ephemeral"] is True
    assert "nothing to delete" in kwargs["embed"].description
    assert "view" not in kwargs


def test_the_command_metadata() -> None:
    assert Forget.forgetme.qualified_name == "forgetme"
    assert Forget.forgetme.extras["category"] == "Info"
    cooldown = Forget.forgetme.cooldown
    assert cooldown is not None
    assert (cooldown.rate, cooldown.per) == (1, 30)


def test_the_confirm_window_is_five_minutes() -> None:
    assert CONFIRM_WINDOW == 300


# ------------------------------------------------------------------------------ button


def click(button: ForgetButton, interaction: StubInteraction) -> None:
    asyncio.run(button.callback(as_interaction(interaction)))


def interaction_with(bot: FakeBot, *, user_id: int = 33) -> StubInteraction:
    interaction = StubInteraction(user_id=user_id)
    interaction.client = bot
    return interaction


def test_the_template_matches_the_custom_id() -> None:
    match = re.fullmatch(ForgetButton.__discord_ui_compiled_template__.pattern, "aha:forget:33:99")

    assert match is not None
    assert (match["owner"], match["expires"]) == ("33", "99")


def test_a_button_is_rebuilt_from_its_custom_id_alone() -> None:
    match = re.fullmatch(
        ForgetButton.__discord_ui_compiled_template__.pattern, "aha:forget:33:1900000100"
    )
    assert match is not None

    button = asyncio.run(
        ForgetButton.from_custom_id(as_interaction(StubInteraction()), cast("Any", Named()), match)
    )

    assert (button.owner_id, button.expires) == (33, 1_900_000_100)


def test_a_confirmed_click_deletes_the_invokers_data(
    monkeypatch: pytest.MonkeyPatch, cases: FakeCases
) -> None:
    cases.count = 3
    jobs, settings, shows = FakeJobs(4), FakeSettings(1), FakeShows(6)
    queue, events = FakeQueue(2), FakeEvents(5)
    database = Named()
    seen: list[Any] = []

    def make_jobs(db: Any) -> FakeJobs:
        seen.append(db)
        return jobs

    def make_settings(db: Any) -> FakeSettings:
        seen.append(db)
        return settings

    def make_usage(db: Any) -> FakeUsage:
        seen.append(db)
        return FakeUsage()

    monkeypatch.setattr(forget_module, "JobStore", make_jobs)
    monkeypatch.setattr(forget_module, "GuildSettingsStore", make_settings)

    def make_shows(db: Any) -> FakeShows:
        seen.append(db)
        return shows

    def make_queue(db: Any) -> FakeQueue:
        seen.append(db)
        return queue

    monkeypatch.setattr(forget_module, "UsageStore", make_usage)
    monkeypatch.setattr(forget_module, "ShowStore", make_shows)
    monkeypatch.setattr(forget_module, "QueueStore", make_queue)

    def make_events(db: Any) -> FakeEvents:
        seen.append(db)
        return events

    exports = FakeExports(1)

    def make_exports(db: Any) -> FakeExports:
        seen.append(db)
        return exports

    monkeypatch.setattr(forget_module, "EventStore", make_events)
    monkeypatch.setattr(forget_module, "ExportStore", make_exports)
    interaction = interaction_with(FakeBot(db=database))

    click(ForgetButton(33, int(NOW) + 10), interaction)

    assert seen == [database] * 7  # all seven stores sit on the bot's own pool
    assert (jobs.users, settings.users, shows.users, queue.users, events.users) == (
        [33],
        [33],
        [33],
        [33],
        [33],
    )
    assert exports.users == [33]
    assert cases.users == [33]
    assert cases.dbs == [database]  # the case store sits on the bot's own database too
    (edited,) = interaction.edited
    assert edited["view"] is None  # the button is gone, so it cannot be pressed twice
    assert edited["embed"].description == (
        "Done. Deleted 4 reminder(s) and scheduled job(s), stopped 6 show subscription(s), "
        "removed 2 queued track(s), removed 5 event answer(s) and event(s) you host, removed 3 "
        "moderation case(s) about you or your name from them, and removed your id from 1 server "
        "setting(s)."
    )


def test_a_click_at_exactly_the_expiry_still_works(monkeypatch: pytest.MonkeyPatch) -> None:
    jobs, settings = FakeJobs(), FakeSettings()
    monkeypatch.setattr(forget_module, "JobStore", lambda db: jobs)
    monkeypatch.setattr(forget_module, "GuildSettingsStore", lambda db: settings)
    monkeypatch.setattr(forget_module, "UsageStore", lambda db: FakeUsage())
    monkeypatch.setattr(forget_module, "ShowStore", lambda db: FakeShows())
    monkeypatch.setattr(forget_module, "QueueStore", lambda db: FakeQueue())
    monkeypatch.setattr(forget_module, "EventStore", lambda db: FakeEvents())
    monkeypatch.setattr(forget_module, "ExportStore", lambda db: FakeExports())
    interaction = interaction_with(FakeBot(db=Named()))

    click(ForgetButton(33, int(NOW)), interaction)

    assert jobs.users == [33]


def test_an_expired_confirmation_deletes_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    jobs, settings = FakeJobs(), FakeSettings()
    monkeypatch.setattr(forget_module, "JobStore", lambda db: jobs)
    monkeypatch.setattr(forget_module, "GuildSettingsStore", lambda db: settings)
    monkeypatch.setattr(forget_module, "UsageStore", lambda db: FakeUsage())
    monkeypatch.setattr(forget_module, "ShowStore", lambda db: FakeShows())
    monkeypatch.setattr(forget_module, "QueueStore", lambda db: FakeQueue())
    monkeypatch.setattr(forget_module, "EventStore", lambda db: FakeEvents())
    monkeypatch.setattr(forget_module, "ExportStore", lambda db: FakeExports())
    interaction = interaction_with(FakeBot(db=Named()))

    click(ForgetButton(33, int(NOW) - 1), interaction)

    assert (jobs.users, settings.users) == ([], [])
    (edited,) = interaction.edited
    assert edited["embed"].description == "This confirmation expired. Run `/forgetme` again."
    assert edited["view"] is None


def test_a_click_without_a_database_says_there_is_nothing_to_delete() -> None:
    interaction = interaction_with(FakeBot(db=None))

    click(ForgetButton(33, int(NOW) + 10), interaction)

    (edited,) = interaction.edited
    assert "nothing to delete" in edited["embed"].description
    assert edited["view"] is None


def test_only_the_invoker_may_confirm() -> None:
    button = ForgetButton(33, int(NOW) + 10)
    stranger = StubInteraction(user_id=99)
    mine = StubInteraction(user_id=33)

    assert asyncio.run(button.interaction_check(as_interaction(stranger))) is False
    assert asyncio.run(button.interaction_check(as_interaction(mine))) is True
    ((kind, content, kwargs),) = stranger.sent
    assert (kind, content, kwargs["ephemeral"]) == (
        "response",
        "This confirmation isn't yours.",
        True,
    )


def test_now_is_unix_time(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.undo()

    import time

    assert abs(forget_module.now() - time.time()) < 5


def test_setup_registers_the_persistent_button_and_the_cog() -> None:
    bot = FakeBot()

    asyncio.run(forget_setup(cast("Any", bot)))

    assert bot.items == [ForgetButton]
    (cog,) = bot.cogs
    assert cog.bot is bot


# ------------------------------------------------------------------------- German


def test_forgetme_speaks_german_to_a_german_client() -> None:
    cog = Forget(cast("Any", FakeBot(db=Named())))
    ctx = StubContext()
    ctx.interaction = Named(locale=discord.Locale.german, guild_locale=None)

    run(cog, ctx)

    ((_, kwargs),) = ctx.replies
    assert kwargs["embed"].title == "Deine Daten löschen?"
    assert kwargs["embed"].description.startswith("Das löscht deine ausstehenden Erinnerungen")
    assert kwargs["view"].children[0].item.label == "Meine Daten löschen"


def test_the_confirm_click_answers_in_german(
    monkeypatch: pytest.MonkeyPatch, cases: FakeCases
) -> None:
    cases.count = 5
    jobs, settings = FakeJobs(2), FakeSettings(1)
    monkeypatch.setattr(forget_module, "JobStore", lambda db: jobs)
    monkeypatch.setattr(forget_module, "GuildSettingsStore", lambda db: settings)
    monkeypatch.setattr(forget_module, "UsageStore", lambda db: FakeUsage())
    monkeypatch.setattr(forget_module, "ShowStore", lambda db: FakeShows())
    monkeypatch.setattr(forget_module, "QueueStore", lambda db: FakeQueue())
    monkeypatch.setattr(forget_module, "EventStore", lambda db: FakeEvents())
    monkeypatch.setattr(forget_module, "ExportStore", lambda db: FakeExports())
    interaction = interaction_with(FakeBot(db=Named()))
    interaction.locale = discord.Locale.german

    click(ForgetButton(33, int(NOW) + 10), interaction)
    assert interaction.edited[0]["embed"].description == (
        "Fertig. 2 Erinnerung(en) und geplante Aufgabe(n) gelöscht, 4 Serien-Abo(s) beendet, "
        "7 Titel aus der Warteschlange entfernt, 3 Event-Antwort(en) und selbst veranstaltete(s) "
        "Event(s) entfernt, 5 Moderationsfall/-fälle über dich oder deinen Namen darin entfernt "
        "und deine ID aus 1 Servereinstellung(en) entfernt."
    )

    expired = interaction_with(FakeBot(db=Named()))
    expired.locale = discord.Locale.german
    click(ForgetButton(33, int(NOW) - 1), expired)
    assert expired.edited[0]["embed"].description == (
        "Diese Bestätigung ist abgelaufen. Führe `/forgetme` erneut aus."
    )

    no_db = interaction_with(FakeBot(db=None))
    no_db.locale = discord.Locale.german
    click(ForgetButton(33, int(NOW) + 10), no_db)
    assert no_db.edited[0]["embed"].description.startswith("Aha speichert in dieser Installation")


# ------------------------------------------------------------- temporary bans in the warning


def test_the_confirmation_lists_every_running_temporary_ban(cases: FakeCases) -> None:
    ends = datetime(2030, 1, 2, 3, 4, tzinfo=UTC)
    cases.bans = [(11, ends), (12, ends)]
    bot = FakeBot(db=Named())
    bot.guilds = {11: Named(name="Cool *Server*")}  # 12 is a server Aha has since left
    cog = Forget(cast("Any", bot))
    ctx = StubContext()

    run(cog, ctx)

    ((_, kwargs),) = ctx.replies
    text = kwargs["embed"].description
    stamp = f"<t:{int(ends.timestamp())}:R>"
    assert text.endswith(
        "**You have 2 temporary ban(s).** Deleting your data cancels the automatic end of each, "
        "so the ban lasts until a moderator lifts it. Aha never lifts a ban, and this does not "
        f"either:\n- Cool \\*Server\\*: would have ended {stamp}\n"
        f"- a server: would have ended {stamp}"
    )
    assert text.startswith("This permanently deletes your pending reminders")
    assert cases.asked == [33]


def test_with_no_temporary_ban_the_confirmation_is_unchanged(cases: FakeCases) -> None:
    cog = Forget(cast("Any", FakeBot(db=Named())))
    ctx = StubContext()

    run(cog, ctx)

    ((_, kwargs),) = ctx.replies
    assert kwargs["embed"].description == (
        "This permanently deletes your pending reminders, the shows you follow, the tracks you "
        "queued, your answers to events and the events you host, any moderation cases recorded "
        "about you, and any other scheduled jobs, and removes your id from server settings you "
        "changed and from moderation cases you handled (the settings and those cases stay with "
        "the server). It cannot be undone. Messages you sent and anything Discord stores, "
        "including any ban or timeout, are not affected.\n\nPress the button within 5 minutes "
        "to confirm."
    )
    assert "temporary ban" not in kwargs["embed"].description


def test_the_warning_button_carries_a_fingerprint_of_the_bans_it_listed(cases: FakeCases) -> None:
    ends = datetime(2030, 1, 2, 3, 4, tzinfo=UTC)
    cases.bans = [(11, ends)]
    cog = Forget(cast("Any", FakeBot(db=Named())))
    ctx = StubContext()

    run(cog, ctx)

    ((_, kwargs),) = ctx.replies
    (button,) = kwargs["view"].children
    assert (
        button.custom_id == f"aha:forget:33:{int(NOW) + CONFIRM_WINDOW}:{fingerprint(cases.bans)}"
    )
    assert len(button.custom_id) <= 100


def test_the_fingerprint_changes_with_the_set_of_bans_and_not_with_their_order() -> None:
    a = datetime(2030, 1, 2, tzinfo=UTC)
    b = datetime(2030, 1, 3, tzinfo=UTC)

    assert fingerprint([(1, a), (2, b)]) == fingerprint([(2, b), (1, a)])
    assert fingerprint([(1, a)]) != fingerprint([(1, a), (2, b)])
    assert fingerprint([(1, a)]) != fingerprint([(1, b)])
    assert len(fingerprint([])) == 8


def test_a_click_after_the_bans_changed_deletes_nothing_and_asks_to_run_it_again(
    cases: FakeCases,
) -> None:
    ends = datetime(2030, 1, 2, tzinfo=UTC)
    cases.bans = [(11, ends), (12, ends)]  # a second ban arrived after the warning
    interaction = interaction_with(FakeBot(db=Named()))
    button = ForgetButton(33, int(NOW) + 10, bans=fingerprint([(11, ends)]))

    click(button, interaction)

    (edited,) = interaction.edited
    assert edited["embed"].description == (
        "Your temporary bans changed since the warning, so nothing was deleted. "
        "Run `/forgetme` again to see the current list."
    )
    assert edited["view"] is None
    assert cases.users == []  # nothing was purged


def test_a_click_with_unchanged_bans_goes_ahead(
    monkeypatch: pytest.MonkeyPatch, cases: FakeCases
) -> None:
    ends = datetime(2030, 1, 2, tzinfo=UTC)
    cases.bans = [(11, ends)]
    for name, fake in (
        ("JobStore", FakeJobs()),
        ("GuildSettingsStore", FakeSettings()),
        ("UsageStore", FakeUsage()),
        ("ShowStore", FakeShows()),
        ("QueueStore", FakeQueue()),
        ("EventStore", FakeEvents()),
        ("ExportStore", FakeExports()),
    ):
        monkeypatch.setattr(forget_module, name, lambda db, fake=fake: fake)
    interaction = interaction_with(FakeBot(db=Named()))

    click(ForgetButton(33, int(NOW) + 10, bans=fingerprint(cases.bans)), interaction)

    assert cases.users == [33]
    assert interaction.edited[0]["embed"].description.startswith("Done.")


def test_a_button_with_a_fingerprint_is_rebuilt_from_its_custom_id() -> None:
    match = re.fullmatch(
        ForgetButton.__discord_ui_compiled_template__.pattern, "aha:forget:33:1900000100:0123abcd"
    )
    assert match is not None

    button = asyncio.run(
        ForgetButton.from_custom_id(as_interaction(StubInteraction()), cast("Any", Named()), match)
    )

    assert (button.owner_id, button.expires, button.bans) == (33, 1_900_000_100, "0123abcd")


def test_a_very_long_ban_list_is_cut_to_fit_one_embed(cases: FakeCases) -> None:
    ends = datetime(2030, 1, 2, tzinfo=UTC)
    cases.bans = [(guild, ends) for guild in range(1, 41)]
    cog = Forget(cast("Any", FakeBot(db=Named())))
    ctx = StubContext()

    run(cog, ctx)

    ((_, kwargs),) = ctx.replies
    text = kwargs["embed"].description
    assert text.count("would have ended") == forget_module.MAX_LISTED_BANS
    assert text.endswith("- …and 25 more")
    assert len(text) < 4096
