"""The mod log: rendering, posting once, and turning native audit entries into cases (#234)."""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime, timedelta
from typing import Any, cast

import discord
import pytest

from aha import modlog
from aha.cogs import modlog as cog_module
from aha.cogs.modlog import ModLog
from aha.cogs.modlog import setup as modlog_setup
from aha.guildsettings_store import GuildSettings
from aha.jobstore import Job
from aha.modcasestore import LOG_KIND
from aha.modlog import MODERATION_ACTIONS, capture, format_length, nonce_for, post_case, render
from tests.helpers import Named
from tests.modfakes import FakeCases, make_case

NOW = datetime(2030, 6, 1, 12, 0, tzinfo=UTC)


def titles(case_kwargs: dict[str, Any], locale: str = "en-US") -> discord.Embed:
    return render(make_case(**case_kwargs), locale)


def fields(embed: discord.Embed) -> dict[str, tuple[str, bool]]:
    return {f.name or "": (f.value or "", bool(f.inline)) for f in embed.fields}


@pytest.mark.parametrize(
    ("seconds", "text"),
    [
        (45, "45s"),
        (60, "1m"),
        (90, "1m 30s"),
        (3600, "1h"),
        (9000, "2h 30m"),
        (7 * 86400, "7d"),
        (86400 + 3661, "1d 1h 1m 1s"),
        (0, "0s"),
    ],
)
def test_a_length_reads_without_words(seconds: int, text: str) -> None:
    assert format_length(seconds) == text


def test_the_nonce_is_stable_short_and_specific_to_the_case() -> None:
    assert nonce_for(11, 3) == nonce_for(11, 3)
    assert len(nonce_for(2**62, 99999)) == 24
    assert len({nonce_for(11, 3), nonce_for(11, 4), nonce_for(12, 3)}) == 3


def test_a_ban_renders_with_its_length_target_moderator_reason_and_end() -> None:
    ends = datetime(2030, 6, 8, tzinfo=UTC)
    embed = titles(
        {
            "case_no": 42,
            "action": "ban",
            "duration_s": 7 * 86400,
            "expires_at": ends,
            "reason": "raid",
            "target_id": 50,
            "moderator_id": 60,
        }
    )

    assert embed.title == "Case #42 · Ban (7d)"
    assert fields(embed) == {
        "Member": ("<@50> (50)", True),
        "Moderator": ("<@60>", True),
        "Reason": ("raid", False),
        "Ends": (f"<t:{int(ends.timestamp())}:R>", True),
    }
    assert embed.color is not None and embed.color.value == 0xED4245


def test_a_plain_case_has_no_length_end_status_or_source_rows() -> None:
    embed = titles({"case_no": 1, "action": "warn"})

    assert embed.title == "Case #1 · Warning"
    assert set(fields(embed)) == {"Member", "Moderator", "Reason"}
    assert fields(embed)["Reason"] == ("none", False)
    assert embed.color is not None and embed.color.value == 0xFEE75C


def test_a_case_without_a_target_or_moderator_hides_and_labels_them() -> None:
    embed = titles({"action": "purge", "target_id": None, "moderator_id": None, "channel_id": 9})

    assert "Member" not in fields(embed)
    assert fields(embed)["Moderator"] == ("unknown", True)
    assert embed.color is not None and embed.color.value == 0x5865F2


def test_status_and_source_appear_only_when_they_say_something() -> None:
    embed = titles({"status": "revoked", "source": "native"})

    assert fields(embed)["Status"] == ("Revoked", True)
    assert fields(embed)["Source"] == ("Done in Discord", True)
    assert "Status" not in fields(titles({"source": "command"}))
    assert fields(titles({"source": "escalation"}))["Source"][0] == "Escalation"
    assert fields(titles({"source": "automod", "status": "expired"}))["Status"][0] == "Expired"


def test_a_reason_cannot_ping_or_format_in_the_log() -> None:
    reason = fields(titles({"reason": "@everyone **loud**"}))["Reason"][0]

    assert "**loud**" not in reason and "\\*\\*loud\\*\\*" in reason
    assert "@everyone" not in reason.replace("@​everyone", "")


def test_the_post_is_in_the_servers_language() -> None:
    embed = titles({"case_no": 5, "action": "kick", "status": "revoked"}, "de")

    assert embed.title == "Fall #5 · Kick"
    assert fields(embed)["Durchgeführt von"] == ("<@60>", True)
    assert fields(embed)["Zustand"] == ("Aufgehoben", True)
    assert "Grund" in fields(embed)


# ------------------------------------------------------------------------------ posting


class Channel:
    def __init__(self, error: BaseException | None = None) -> None:
        self.error = error
        self.sent: list[dict[str, Any]] = []

    async def send(self, *args: Any, **kwargs: Any) -> Any:
        import inspect

        inspect.signature(discord.abc.Messageable.send).bind(self, *args, **kwargs)
        if self.error is not None:
            raise self.error
        self.sent.append(kwargs)
        return Named(id=9001)


def job(guild_id: int | None = 11, case_no: Any = 7) -> Job:
    return Job(3, LOG_KIND, NOW, None, guild_id, {"case_no": case_no}, 1)


class Wiring:
    def __init__(self, channel: Channel | None = None, channel_id: int | None = 55) -> None:
        self.channel = channel or Channel()
        self.channel_id = channel_id
        self.fetched: list[int] = []
        self.asked: list[int] = []
        self.locales: list[int] = []

    async def log_channel_of(self, guild_id: int) -> int | None:
        self.asked.append(guild_id)
        return self.channel_id

    async def fetch_channel(self, channel_id: int) -> Any:
        self.fetched.append(channel_id)
        return self.channel

    async def locale_of_guild(self, guild_id: int) -> str:
        self.locales.append(guild_id)
        return "de"


def run_post(wiring: Wiring, cases: FakeCases, the_job: Job) -> None:
    asyncio.run(
        post_case(
            the_job,
            cast("Any", cases),
            wiring.log_channel_of,
            wiring.fetch_channel,
            wiring.locale_of_guild,
        )
    )


def test_a_case_is_posted_once_with_no_pings_and_a_stable_nonce() -> None:
    cases, wiring = FakeCases(), Wiring()
    cases.cases[(11, 7)] = make_case(case_no=7, action="ban")

    run_post(wiring, cases, job())

    ((sent),) = wiring.channel.sent
    assert sent["embed"].title == "Fall #7 · Bann"  # in the server's language
    assert sent["nonce"] == nonce_for(11, 7)
    mentions = sent["allowed_mentions"]
    assert (mentions.everyone, mentions.users, mentions.roles, mentions.replied_user) == (
        False,
        False,
        False,
        False,
    )
    assert wiring.fetched == [55] and wiring.asked == [11] and wiring.locales == [11]
    assert cases.logged == [(11, 7, 9001)]


def test_a_case_that_already_has_a_post_is_not_posted_again() -> None:
    cases, wiring = FakeCases(), Wiring()
    cases.cases[(11, 7)] = make_case(case_no=7, log_message_id=123)

    run_post(wiring, cases, job())

    assert wiring.channel.sent == [] and cases.logged == [] and wiring.fetched == []


def test_a_forgotten_case_or_a_server_without_a_mod_log_posts_nothing() -> None:
    cases, wiring = FakeCases(), Wiring()
    run_post(wiring, cases, job())  # no such case: it was deleted
    cases.cases[(11, 7)] = make_case(case_no=7)
    wiring = Wiring(channel_id=None)
    run_post(wiring, cases, job())  # the mod log was switched off

    assert wiring.channel.sent == [] and wiring.fetched == []


@pytest.mark.parametrize(
    "bad", [job(guild_id=None), job(case_no="7"), job(case_no=None)], ids=["guild", "str", "none"]
)
def test_a_malformed_job_is_ignored(bad: Job, caplog: pytest.LogCaptureFixture) -> None:
    cases, wiring = FakeCases(), Wiring()

    with caplog.at_level(logging.WARNING, logger="aha.modlog"):
        run_post(wiring, cases, bad)

    assert caplog.messages == ["Ignoring a malformed mod log job"]
    assert wiring.asked == []


@pytest.mark.parametrize("status", [403, 404])
def test_a_forbidden_or_deleted_channel_loses_nothing_and_is_dropped(
    status: int, caplog: pytest.LogCaptureFixture
) -> None:
    error_class = discord.Forbidden if status == 403 else discord.NotFound
    cases = FakeCases()
    wiring = Wiring(Channel(error_class(cast("Any", Named(status=status, reason="x")), "no")))
    cases.cases[(11, 7)] = make_case(case_no=7)

    with caplog.at_level(logging.WARNING, logger="aha.modlog"):
        run_post(wiring, cases, job())

    assert caplog.messages == ["Could not post a case to the mod log"]
    assert cases.logged == []


def test_a_server_error_is_raised_so_the_scheduler_retries() -> None:
    cases = FakeCases()
    wiring = Wiring(Channel(discord.HTTPException(cast("Any", Named(status=500, reason="x")), "x")))
    cases.cases[(11, 7)] = make_case(case_no=7)

    with pytest.raises(discord.HTTPException):
        run_post(wiring, cases, job())


# ---------------------------------------------------------------------------- capture


def entry(action: discord.AuditLogAction, **kwargs: Any) -> Any:
    values: dict[str, Any] = {
        "action": action,
        "user_id": 60,
        "target": Named(id=50),
        "reason": "spam",
        "id": 9000,
        "guild": Named(id=11),
        "after": Named(),
        "created_at": NOW,
    }
    values.update(kwargs)
    return Named(**values)


def do_capture(cases: FakeCases, the_entry: Any, bot_id: int = 99) -> Any:
    return asyncio.run(capture(the_entry, cast("Any", cases), bot_id=bot_id))


@pytest.mark.parametrize(
    ("action", "case_action", "closes"),
    [
        (discord.AuditLogAction.ban, "ban", True),
        (discord.AuditLogAction.unban, "unban", True),
        (discord.AuditLogAction.kick, "kick", False),
    ],
)
def test_ban_unban_and_kick_entries_become_the_matching_native_cases(
    action: discord.AuditLogAction, case_action: str, closes: bool
) -> None:
    cases = FakeCases()

    case = do_capture(cases, entry(action))

    assert case is not None and case.action == case_action
    assert cases.opened == [
        {
            "guild_id": 11,
            "action": case_action,
            "target_id": 50,
            "moderator_id": 60,
            "reason": "spam",
            "duration_s": None,
            "expires_at": None,
            "source": "native",
            "audit_entry_id": 9000,
            "close_bans": closes,
        }
    ]


def test_a_timeout_entry_records_when_it_ends() -> None:
    cases = FakeCases()
    ends = NOW + timedelta(hours=2)
    the_entry = entry(discord.AuditLogAction.member_update, after=Named(timed_out_until=ends))

    do_capture(cases, the_entry)

    (opened,) = cases.opened
    assert (opened["action"], opened["duration_s"], opened["expires_at"]) == ("timeout", 7200, ends)
    assert (opened["source"], opened["close_bans"]) == ("native", False)


def test_a_timeout_that_ends_before_it_is_seen_still_has_a_positive_length() -> None:
    cases = FakeCases()
    the_entry = entry(
        discord.AuditLogAction.member_update,
        after=Named(timed_out_until=NOW - timedelta(seconds=5)),
    )

    do_capture(cases, the_entry)

    assert cases.opened[0]["duration_s"] == 1


def test_clearing_a_timeout_is_an_untimeout_with_no_end() -> None:
    cases = FakeCases()
    the_entry = entry(discord.AuditLogAction.member_update, after=Named(timed_out_until=None))

    do_capture(cases, the_entry)

    (opened,) = cases.opened
    assert (opened["action"], opened["duration_s"], opened["expires_at"]) == (
        "untimeout",
        None,
        None,
    )


@pytest.mark.parametrize(
    "the_entry",
    [
        entry(discord.AuditLogAction.member_update),  # a nickname or role change, not a timeout
        entry(discord.AuditLogAction.member_role_update),
        entry(discord.AuditLogAction.channel_create),
        entry(discord.AuditLogAction.ban, target=None),
    ],
    ids=["other-update", "roles", "other-action", "no-target"],
)
def test_entries_that_are_not_moderation_open_nothing(the_entry: Any) -> None:
    cases = FakeCases()

    assert do_capture(cases, the_entry) is None
    assert cases.opened == []


def test_what_aha_did_itself_is_not_recorded_twice() -> None:
    cases = FakeCases()

    assert do_capture(cases, entry(discord.AuditLogAction.ban, user_id=99), bot_id=99) is None
    assert cases.opened == [] and "case" not in cases.log


def test_a_replayed_entry_opens_no_second_case() -> None:
    cases = FakeCases()

    first = do_capture(cases, entry(discord.AuditLogAction.kick))
    again = do_capture(cases, entry(discord.AuditLogAction.kick))

    assert first is not None and again is None
    assert len(cases.opened) == 1


def test_the_reason_is_clipped_and_a_missing_one_is_empty() -> None:
    cases = FakeCases()

    do_capture(cases, entry(discord.AuditLogAction.kick, reason="x" * 600, id=1))
    do_capture(cases, entry(discord.AuditLogAction.kick, reason=None, id=2))

    assert [len(o["reason"]) for o in cases.opened] == [512, 0]


def test_a_target_without_an_id_is_ignored() -> None:
    cases = FakeCases()

    assert do_capture(cases, entry(discord.AuditLogAction.ban, target=Named())) is None


# ------------------------------------------------------------------------------ the cog


class FakeBot:
    def __init__(self, db: Any = None) -> None:
        self.db = db
        self.user: Any = Named(id=99)
        self.scheduler: Any = None
        self.cogs: list[Any] = []
        self.guild_settings: Any = Named(get=self._get)
        self.settings = GuildSettings(11, mod_log_channel_id=55)
        self.fetched: list[int] = []

    async def _get(self, guild_id: int) -> GuildSettings:
        return self.settings

    async def fetch_channel(self, channel_id: int) -> Any:
        self.fetched.append(channel_id)
        return Channel()

    async def add_cog(self, cog: Any) -> None:
        self.cogs.append(cog)


@pytest.fixture
def stores(monkeypatch: pytest.MonkeyPatch) -> Any:
    cases = FakeCases()
    dbs: list[Any] = []

    def make(db: Any) -> FakeCases:
        dbs.append(db)
        return cases

    monkeypatch.setattr(cog_module, "ModCaseStore", make)
    return Named(cases=cases, dbs=dbs)


def test_the_listener_records_a_native_ban_for_a_server_with_a_mod_log(stores: Any) -> None:
    bot = FakeBot(db=Named())

    asyncio.run(
        ModLog(cast("Any", bot)).on_audit_log_entry_create(entry(discord.AuditLogAction.ban))
    )

    assert [o["action"] for o in stores.cases.opened] == ["ban"]
    assert stores.dbs == [bot.db]


@pytest.mark.parametrize(
    "settings",
    [GuildSettings(11), GuildSettings(11, mod_log_channel_id=55, mod_capture=False)],
    ids=["no-mod-log", "capture-off"],
)
def test_the_listener_records_nothing_until_a_server_chose_to(stores: Any, settings: Any) -> None:
    bot = FakeBot(db=Named())
    bot.settings = settings

    asyncio.run(
        ModLog(cast("Any", bot)).on_audit_log_entry_create(entry(discord.AuditLogAction.ban))
    )

    assert stores.cases.opened == []


def test_the_listener_does_nothing_without_a_database_or_before_login(stores: Any) -> None:
    for bot in (FakeBot(db=None), FakeBot(db=Named())):
        bot.user = None if bot.db is not None else bot.user
        asyncio.run(
            ModLog(cast("Any", bot)).on_audit_log_entry_create(entry(discord.AuditLogAction.ban))
        )

    assert stores.cases.opened == []


def test_the_listener_skips_what_aha_did(stores: Any) -> None:
    bot = FakeBot(db=Named())

    asyncio.run(
        ModLog(cast("Any", bot)).on_audit_log_entry_create(
            entry(discord.AuditLogAction.ban, user_id=99)
        )
    )

    assert stores.cases.opened == []


def test_a_failure_while_capturing_is_logged_not_raised(
    stores: Any, caplog: pytest.LogCaptureFixture
) -> None:
    stores.cases.fail_open = RuntimeError("down")
    bot = FakeBot(db=Named())

    with caplog.at_level(logging.ERROR, logger="aha.cogs.modlog"):
        asyncio.run(
            ModLog(cast("Any", bot)).on_audit_log_entry_create(entry(discord.AuditLogAction.ban))
        )

    assert caplog.messages == ["Could not record a native moderation action"]


def test_the_post_job_asks_for_the_cases_own_server(stores: Any) -> None:
    bot = FakeBot(db=Named())
    asked: list[int] = []

    async def spy(guild_id: int) -> GuildSettings:
        asked.append(guild_id)
        return GuildSettings(guild_id, mod_log_channel_id=55)

    bot.guild_settings = Named(get=spy)
    stores.cases.cases[(11, 7)] = make_case(case_no=7)

    asyncio.run(ModLog(cast("Any", bot)).post(job()))

    assert asked == [11, 11]  # the channel, then the language


def test_the_post_job_uses_the_servers_channel_and_language(stores: Any) -> None:
    bot = FakeBot(db=Named())
    bot.settings = GuildSettings(11, locale="de", mod_log_channel_id=55)
    stores.cases.cases[(11, 7)] = make_case(case_no=7, action="kick")

    asyncio.run(ModLog(cast("Any", bot)).post(job()))

    assert bot.fetched == [55]
    assert stores.cases.logged == [(11, 7, 9001)]
    assert stores.dbs == [bot.db]


def test_the_post_job_defaults_to_english_and_ignores_missing_wiring(stores: Any) -> None:
    bot = FakeBot(db=Named())
    stores.cases.cases[(11, 7)] = make_case(case_no=7, action="kick")
    asyncio.run(ModLog(cast("Any", bot)).post(job()))
    asyncio.run(ModLog(cast("Any", FakeBot(db=None))).post(job()))
    asyncio.run(ModLog(cast("Any", bot)).post(job(guild_id=None)))

    assert stores.cases.logged == [(11, 7, 9001)]


def test_setup_registers_the_handler_when_there_is_a_scheduler() -> None:
    registered: list[tuple[str, Any]] = []
    bot = FakeBot()
    bot.scheduler = Named(register=lambda kind, handler: registered.append((kind, handler)))

    asyncio.run(modlog_setup(cast("Any", bot)))

    (cog,) = bot.cogs
    assert registered == [(LOG_KIND, cog.post)] and cog.bot is bot
    bare = FakeBot()
    asyncio.run(modlog_setup(cast("Any", bare)))
    assert len(bare.cogs) == 1


def test_the_listener_ignores_other_audit_entries_before_looking_anything_up(stores: Any) -> None:
    bot = FakeBot(db=Named())
    looked_up: list[int] = []

    async def spy(guild_id: int) -> GuildSettings:
        looked_up.append(guild_id)
        return bot.settings

    bot.guild_settings = Named(get=spy)

    asyncio.run(
        ModLog(cast("Any", bot)).on_audit_log_entry_create(
            entry(discord.AuditLogAction.message_delete)
        )
    )

    assert looked_up == [] and stores.cases.opened == []
    assert discord.AuditLogAction.ban in MODERATION_ACTIONS


def test_every_label_of_a_post_is_in_the_servers_language() -> None:
    ends = datetime(2030, 6, 8, tzinfo=UTC)
    embed = render(
        make_case(
            action="timeout",
            moderator_id=None,
            reason="",
            expires_at=ends,
            status="revoked",
            source="native",
        ),
        "de",
    )

    assert fields(embed) == {
        "Mitglied": ("<@50> (50)", True),
        "Durchgeführt von": ("unbekannt", True),
        "Grund": ("keiner", False),
        "Endet": (f"<t:{int(ends.timestamp())}:R>", True),
        "Zustand": ("Aufgehoben", True),
        "Quelle": ("In Discord erledigt", True),
    }
    assert embed.description == ""  # the title and fields say it all


def test_a_post_has_no_description_text() -> None:
    assert render(make_case(), "en-US").description == ""


# ------------------------------------------------------------------ refreshing a post


class Partial:
    def __init__(self, error: BaseException | None) -> None:
        self.error = error
        self.edits: list[dict[str, Any]] = []

    async def edit(self, **kwargs: Any) -> None:
        import inspect

        inspect.signature(discord.PartialMessage.edit).bind(self, **kwargs)
        if self.error is not None:
            raise self.error
        self.edits.append(kwargs)


class RefreshChannel:
    def __init__(self, error: BaseException | None = None) -> None:
        self.partial = Partial(error)
        self.asked: list[int] = []

    def get_partial_message(self, message_id: int) -> Partial:
        self.asked.append(message_id)
        return self.partial


def refresh(case: Any, channel_id: int | None, channel: RefreshChannel) -> bool:
    async def fetch(channel_id: int) -> RefreshChannel:
        assert channel_id == 555
        return channel

    return asyncio.run(modlog.refresh_post(case, channel_id, fetch, "de"))


def test_a_case_with_a_post_has_it_redrawn_in_the_servers_language_without_pings() -> None:
    channel = RefreshChannel()

    done = refresh(make_case(case_no=4, log_message_id=999, reason="neu"), 555, channel)

    assert done is True and channel.asked == [999]
    (sent,) = channel.partial.edits
    assert sent["embed"].title == "Fall #4 · Verwarnung"
    assert sent["allowed_mentions"].users is False


def test_a_case_with_no_post_or_no_mod_log_has_nothing_to_redraw() -> None:
    channel = RefreshChannel()

    assert refresh(make_case(log_message_id=None), 555, channel) is False
    assert refresh(make_case(log_message_id=9), None, channel) is False
    assert channel.asked == []


@pytest.mark.parametrize("error", [discord.Forbidden, discord.NotFound, discord.HTTPException])
def test_a_post_that_cannot_be_edited_is_reported_not_raised(
    error: type[discord.HTTPException], caplog: pytest.LogCaptureFixture
) -> None:
    channel = RefreshChannel(error(cast("Any", Named(status=403, reason="x")), "no"))

    with caplog.at_level(logging.WARNING, logger="aha.modlog"):
        done = refresh(make_case(log_message_id=9), 555, channel)

    assert done is False and caplog.messages == ["Could not update a case in the mod log"]


def test_a_channel_that_cannot_hold_messages_is_reported_not_raised(
    caplog: pytest.LogCaptureFixture,
) -> None:
    async def fetch(channel_id: int) -> Any:
        return Named()  # a category or forum: no get_partial_message

    with caplog.at_level(logging.WARNING, logger="aha.modlog"):
        done = asyncio.run(modlog.refresh_post(make_case(log_message_id=9), 555, fetch, "en-US"))

    assert done is False and caplog.messages == ["Could not update a case in the mod log"]
