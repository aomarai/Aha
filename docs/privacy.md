# Privacy policy (DRAFT)

> **Draft for the repository owner's review.** It describes what the code does today and what is
> planned; it is not legal advice. It must be reviewed, adjusted for how and where the bot is
> actually run, and published at a stable URL before the bot reaches 75 servers (Discord requires a
> privacy policy and terms to verify an app). The rule about database tables, below, is enforced by a test.

Aha is an open-source Discord bot. This policy explains what it handles when you use it. If you run
your own copy, **you** are the operator of that copy, and this describes what the software does.

## What Aha receives and keeps today

| What | Why | Kept |
|------|-----|------|
| Your Discord **user ID**, the **server and channel IDs**, the **command name** and **the names (never the values) of its options**, and when you ran a command | operating and debugging the bot; an audit trail of who ran what | In the operator's **logs** only, for as long as the operator's log store keeps them (the project recommends 30 days). Not in a database. |
| **Messages** | not used | Aha subscribes to no message events and does not request the Message Content privileged intent. Commands are slash commands and menus only. |
| **The link** you give `/url` | to show a preview | The page title and description are cached **in memory for 5 minutes** to avoid re-fetching, then discarded. |
| Server settings (`/configure`) | to apply a server's choices (log channel, disabled commands) | The server id, the settings and the **id of the admin who last changed them**, until an admin resets them or Aha has been out of the server for **30 days**, then deleted. |
| Summaries (`/summarize`, "Summarize" menu) | to summarize text you ask about | **Off in every server until a server admin turns it on** (`/configure summaries on`), and unavailable unless the operator configured an API key. When used, **the text you ask to summarize is sent to Anthropic's Claude API** and the summary is shown only to you; Aha does not store the text or the summary. It keeps a **daily counter per user** (no text) for 7 days to enforce a limit; a daily clean-up deletes older counters even for people who never use it again. Anthropic's own terms and retention apply to what it receives. |
| Reminders (`/remind`) | to deliver your reminder later | Your user id, server id, channel id and the reminder text are stored **until it is delivered or you cancel it** (`/unremind`); failed deliveries are kept at most 7 days. |
| Show reminders (`/watch`) | to remind you when a show's next episode comes out | Your user id, the show's TVmaze id and name, where to remind you (a direct message, or the channel and server id), how long before, your language, **until you stop following the show (`/unwatch`) or it ends**; plus one scheduled job for the next episode. Only the show title you typed is sent to TVmaze (never your id). |
| Events (`/event`) | to let people sign up for an event and remind those who did | For an event: the server and channel id, the host's user id, the title, description, start time, the timezone you typed, your language, the id of the role to ping (a server role, never a person) and one scheduled job. For each answer: the user id, going, maybe or can't, the guests and the note you typed (a note is shown to everyone who can see the event). **Kept until a week after the event starts, or until the host cancels it and the week passes**; `/forgetme` deletes your answers and the events you host at once, and a departed server's events are deleted after 30 days. |
| Music (`/play`, `/queue`) | to play the YouTube video you link, and keep the queue across restarts | The video id, its title and length, your user id and the server id are stored **until the track has played, been skipped or removed, or the queue is stopped** (`/forgetme` deletes the tracks you queued; a departed server's queue is deleted after 30 days). The video id is sent to the bot's own audio server, which fetches the audio from YouTube (YouTube sees requests from the bot's address for the videos people play). Logs keep the video id, never your command text. |
| Voice (`/join`, `/leave`) | to join your voice channel and leave when nobody is listening | Discord tells the bot who is in which voice channel (a non-privileged "voice states" event). It is held **in memory only** while the bot runs, never stored. The bot joins deafened: it never receives or records audio. |
| Moderation cases (`/case`, and the moderation commands) | to give a server's moderators a consistent record of what was done; to give a server's moderation cases consecutive numbers; to confirm a sanction before it is carried out; to act on warnings the way a server's admin chose | For each action a moderator takes through Aha (or, if the server switches it on, one taken in Discord's own interface): the server id, a case number, what was done, the member it was done to, the moderator, the reason they typed (at most 512 characters), how long it lasts and when it ends, where it happened (for a clean-up or a channel lock), and the time. **Each server chooses how long to keep cases, 30 to 730 days (365 unless it chose otherwise)** with `/configure mod-retention`, and a daily clean-up deletes older ones; a ban or timeout that is still running is kept until it ends plus that period. **A case is only Aha's note: Discord is the record of the ban or timeout itself, so deleting a case never lifts one.** `/forgetme` deletes every case about you at once (and warns you first if you have a temporary ban, because deleting its case cancels the automatic end: the ban then lasts until a moderator lifts it) and removes your id from cases you handled (they stay for the server). Deleting a server's settings (`/serverdata delete settings`) also resets its retention to the default 365 days. A kick, ban or softban first waits for its confirm button for 2 minutes (the moderator's and the member's ids and the reason), deleted when used and by the daily clean-up. Unless the server turned it off (`/configure mod-dm off`), Aha sends a **direct message** to a person it warns, times out, kicks or bans, naming the server, the end of a timeout or temporary ban, and the reason; it does this before a kick or ban because afterwards the person may share no server with Aha, it waits two seconds at most, and it is not retried. Every sanction carries the moderator's name and id in Discord's audit log. A temporary ban owns one scheduled job that lifts it. Moderators can add a private staff **note** about a member (`/note`); it is never sent to the person, is shown only to staff, and, like any case about you, is included in `/mydata` (without the moderator's name) and deleted by `/forgetme`. A warning counts as active for a number of days the server chooses (90 unless it chose otherwise) and is then marked expired; it stays in the history until retention deletes it. **Escalation is off unless a server's admin switches it on** by setting rules (`/configure escalation`: how many active warnings make Aha time out, kick or ban, and for how long); Aha then acts by itself when a warning brings a member to a threshold, as its own recorded case, and only if the moderator who warned could have done it themselves. The rules hold no personal data. If the server sets a **mod log** channel (`/configure mod-log`), each case is also posted there as a message (the member, the moderator, the reason), so the server should keep that channel to staff, and Aha then also records **bans, kicks and timeouts a moderator does in Discord's own interface** (read from Discord's audit log, which needs the *View Audit Log* permission; only entries from after that point exist; `/configure mod-capture off` stops it). Cases made before a mod log was set are not posted afterwards. A departed server's cases are deleted after 30 days. Cases are never shared between servers. |
| Data export (`/mydata`) | to limit how often you can export your data | The time of your last export, **deleted a day later** by the daily clean-up and at once by `/forgetme`. The export itself is built in memory, sent only to you and never stored or logged. |
| Polls and reactions | `/poll` creates a native Discord poll; "Count reactions" reads a message's reaction counts | **Discord** stores polls and votes, not Aha. |

Aha does **not** store the text of your commands, your messages, or any profile. It sends nothing to
advertisers and does not sell data.

## Planned data (not collected yet)

When the features on the roadmap are built, Aha will keep the following **in a PostgreSQL database**.
Nothing below is collected until that feature ships and this section is updated.

| Feature | Data | Kept until |
|---------|------|-----------|
| `/remind` | your user ID, the channel, the reminder text, the time | the reminder is delivered or you cancel it, then deleted |
| `/config` | a server's settings (language, disabled commands, a log channel) | the bot is removed from the server **plus 30 days** (so a short kick and re-add does not lose them), then deleted |
| `/summarize` (optional, off by default) | the text you submit is sent to the Claude API (Anthropic) to produce the summary; a per-user daily usage **count** is kept | the text is not stored by Aha; counts for 30 days |

Every table in the database must declare how to delete a user's or a server's rows, why it exists
and how long its rows are kept (`src/aha/datainventory.py`); a test fails if a migration adds a table
without doing so. The rules behind this are in [data-rules.md](data-rules.md).

## How the data is protected

- **Encrypted at rest.** The database volumes and the backups sit on encrypted storage (LUKS volumes,
  and Longhorn backups of them stay encrypted), and each nightly dump is additionally encrypted with
  a public key whose private half is held by the operator outside the server. The status of each
  environment and the key custody are in
  [runbooks/postgres.md](runbooks/postgres.md). If you run your own copy, encryption at rest is your
  responsibility; that page says how.
- **Least privilege.** The bot connects as a role that can change data but not the schema; the database
  is reachable only from the bot, its migration job and its backup job (a network policy).
- **No secrets in logs.** The bot token is masked in every log line, and logs hold ids and option names,
  never the text of commands.
- **If something goes wrong.** An incident is handled by the
  [runbook](runbooks/security-incident.md): contain it, find what was exposed, and tell Discord and the
  people affected as the law and Discord's terms require.

## Permissions Aha can ask for

The plain invite asks for the four it needs to talk (View Channel, Send Messages, Embed Links, Read
Message History). The moderation invite adds the following, each used only when a moderator runs the
matching command, and never in the background:

- **Kick, Ban and Moderate Members**: to kick, ban or time out someone a moderator names.
- **View Audit Log**: to read the reason and the moderator of an action taken in Discord's own
  interface, so it can be recorded as a case (when that feature is switched on).
- **Manage Messages, Nicknames, Roles and Channels**: for the clean-up, nickname, role and channel
  commands, on the person or channel a moderator names.
- **Manage Server**: only for AutoMod rules, bulk ban and lockdown.

Aha checks that the moderator holds the same permission (and a higher role than the member they
act on) before it uses any of them; `/modsetup` shows what is missing.

## Who else sees data

- **Discord** processes everything you do in Discord, under its own policy.
- **The hosting provider** of the operator (for the official instance, a home server).
- **YouTube**, when you use `/play`: the bot's audio server requests the video you linked from YouTube. It receives no Discord identity from the bot.
- **Anthropic**, only if `/summarize` is enabled for a server and you use it.
- **TVmaze** (<https://www.tvmaze.com>), when you use `/watch`: it receives the show title you type
  (and the id of the show you pick) from the bot's address, never your Discord identity. Schedule data
  is provided by TVmaze under CC BY-SA 4.0.

## Your choices

- **Get a copy of your data**: run `/mydata`. Aha replies, visible only to you, with a JSON file
  holding every row it stores about you, grouped by table and then by server (`none` for rows that
  belong to no server, such as a direct-message show reminder). It works in direct messages too, and
  can be used once an hour. The file has `schema` (the layout version, now `1`), `generated_at`,
  `user_id` and `tables`; a very large export is split into several files that each repeat the
  header and add `part` and `parts`. Times are ISO 8601 in UTC, and ids too large for JavaScript
  numbers are strings. It does not include other people's answers to an event you host, and what
  Discord itself stores is not Aha's to export.
- **Delete your data**: run `/forgetme` and press the confirm button (it expires after 5 minutes).
  It deletes your pending reminders, the shows you follow and any other scheduled jobs, and removes your id from server
  settings you changed (the settings stay with the server). Log lines are not in the database; ask
  the operator about those.
- **Server owners and administrators** can run `/serverdata export` to get a private JSON copy of
  everything Aha stores for their server (user ids appear as stored; the text of members' reminders
  is not included, because it is private to them), and `/serverdata delete` to delete it now instead
  of waiting for the 30 days after the bot leaves. Deleting can cover everything or one feature
  (settings, events, music, show reminders, reminders set in the server); it shows how many rows
  each table would lose and asks for a confirmation button first. Only the server's owner or an
  administrator may use it: Manage Server is not enough. It does not touch what people can do
  with `/forgetme` and `/mydata` for themselves.
- **Stop**: remove the bot from your server, or stop using its commands. Its server data is deleted
  after 30 days.
- **Ask or complain**: open an issue at <https://github.com/aomarai/Aha/issues>, or contact the
  operator privately through the repository's security advisory form for anything sensitive.
- **Report a problem or misuse**: `/about` links to the issue chooser, which has a bug report, an
  **abuse report** (a server using Aha to harass people) and the private advisory form. The operator
  reviews reports on a best-effort basis, at least weekly; a report of unauthorised access to data is
  handled at once, following the [incident runbook](runbooks/security-incident.md), which includes
  telling Discord and the people affected as the law and Discord's terms require.

## Children

Aha follows Discord's minimum age. It does not knowingly collect data from anyone below it.

## Changes

Changes are made in this file; its history is public in the repository.
