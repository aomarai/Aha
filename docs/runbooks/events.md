# Runbook: events

How `/event` works, what is stored and what to check when something looks wrong. Design and wiring
are in `src/aha/cogs/events.py` and `src/aha/eventstore.py`; the privacy side is in
[privacy.md](../privacy.md).

## How it fits together

| Part | What it holds |
|------|---------------|
| `events` | One row per event: server, channel, card message, host, title, description, start, reminder lead, status (`open`, `cancelled`, `started`), language, the IANA zone the host typed (`NULL` for events from before #200, shown in UTC), the role to ping (`ping_role_id`, `NULL` for none) and who the reminder pings (`ping_mode`: `attendees`, `role` or `both`, #201), the edit counter `version` and the id of its live job. |
| `event_rsvps` | One row per person per event: going, maybe or no, guests (0 to 9) and a note (200 characters). Deleted with the event. |
| `scheduled_jobs` (kind `event`) | One live job per event, with the server id only: the reminder, then the start, then the purge. |
| The card | An embed with three buttons (`aha:rsvp:<answer>:<event id>`). It is redrawn from the database on every answer, so nothing about an event lives in a process. |

An event moves `open` -> `started` (or `cancelled`) and is deleted a week after the start (or the
cancellation). Each step is a compare-and-swap on `events.job_id`: a job delivered twice, or one that
belongs to an event that moved on, does nothing the second time.

## Editing an event

`/editevent` (the host, or anyone with Manage Events) opens a form prefilled with what the event
stores: title, start, description, reminder lead and the zone the host typed. The form carries only
the event id and the `version` it was prefilled from; the submit re-reads and re-validates
everything. The edit is one transaction under `FOR UPDATE`: when `version` no longer matches, the
editor is told the event changed meanwhile and can open `/editevent` again — two people editing the
same event at the same moment, exactly one wins.

When the start or the lead moved, the live job is deleted and re-staged by the same rule as at
create (a reminder when it is still more than a minute away, the start otherwise), and the channel
gets one notice that mentions those who answered Going or Maybe. The notice carries the event id and
the new `version` as its nonce, so a redelivery does not ping twice; a notice Discord refuses is
logged (`Event N: the channel does not take the move notice`) and the edit stands. A race with the
scheduler is benign: `deliver` re-reads the event and returns when its `job_id` is no longer the
job's, and a reminder for the old time that is already past its check can still go out — rare,
accepted.

## Role pings (#201)

`/event role:` picks a role and `ping:` says who the reminder pings: the people who answered
(`attendees`, the default), the role (`role`) or both (`both`). With a role and `role` or `both`, the
card is posted with the role mention in its content, so the role's members are notified that the
event exists, and the reminder pings the role in its first message. The card shows "Pings: @Role".
`/editevent`'s `role:` parameter changes or clears the role (clearing resets `ping_mode` to
`attendees`); the mode itself is set at create.

A role is refused at create or edit unless it belongs to the server, is not `@everyone`, is not
managed, and is either mentionable or mentionable by the invoker (who then needs Mention Everyone) —
a host must not be able to use the bot to ping a role they could not ping themselves. A
non-mentionable role additionally needs Aha to have Mention Everyone in the channel (the invite
permissions deliberately leave it out), so the command explains instead of posting a ping that
silently does nothing.

At delivery the role is re-read from the guild cache: a deleted role falls back to pinging the
attendees (logged, `the ping role … is gone`), and a role that stopped being mentionable is still
sent (logged when Aha may not Mention Everyone, so Discord simply does not notify). The host's
permission is **not** re-checked at delivery: it was checked when the event was configured, as with
Discord's own scheduled events.

## When something looks wrong

- **A reminder did not go out.** Check the bot can send in the event's channel (View Channel and Send
  Messages): a channel it cannot use is logged (`Event N: no channel to remind in`, or `the channel
  does not take the reminder`) and skipped, and the event goes on to its start. Nobody who answered
  Going or Maybe means no message. A reminder that runs after the start is not sent.
- **A role was not pinged.** Either it was deleted — the reminder falls back to the attendees and
  logs `the ping role … is gone` — or it stopped being mentionable while Aha lacks Mention Everyone
  (logged, and the message goes out without notifying). Check the role's settings and Aha's
  permissions in the event's channel.
- **The card still shows buttons after the start.** The start job redraws the card; if Discord
  refused (`Could not update the card of event N`) the buttons stay, but a click is refused with "not
  taking answers any more" because the event is `started`.
- **Clicks say "This event does not exist any more".** The event was purged, or its host used
  `/forgetme` (that deletes the events they host).
- **`/event` says events need a database.** The pod runs without `DATABASE_URL`.
- **An edit says the event changed while the form was open.** Someone edited it in between: the
  `version` the form carried is stale. Opening `/editevent` again shows the current values.
- **A job for an event shows as dead in `scheduled_jobs`.** `kind = 'event'` jobs are retried with
  back-off if Discord is down; one that keeps failing is kept dead for a week for debugging.

## Limits

25 open events per server, 10 per host, a start between a minute and a year ahead, a reminder lead of
up to 7 days, at most 5 reminder messages (about 360 people are pinged; a larger event logs how many
were not).
