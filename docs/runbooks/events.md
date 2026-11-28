# Runbook: events

How `/event` works, what is stored and what to check when something looks wrong. Design and wiring
are in `src/aha/cogs/events.py` and `src/aha/eventstore.py`; the privacy side is in
[privacy.md](../privacy.md).

## How it fits together

| Part | What it holds |
|------|---------------|
| `events` | One row per event: server, channel, card message, host, title, description, start, reminder lead, status (`open`, `cancelled`, `started`), language and the id of its live job. |
| `event_rsvps` | One row per person per event: going, maybe or no, guests (0 to 9) and a note (200 characters). Deleted with the event. |
| `scheduled_jobs` (kind `event`) | One live job per event, with the server id only: the reminder, then the start, then the purge. |
| The card | An embed with three buttons (`aha:rsvp:<answer>:<event id>`). It is redrawn from the database on every answer, so nothing about an event lives in a process. |

An event moves `open` -> `started` (or `cancelled`) and is deleted a week after the start (or the
cancellation). Each step is a compare-and-swap on `events.job_id`: a job delivered twice, or one that
belongs to an event that moved on, does nothing the second time.

## When something looks wrong

- **A reminder did not go out.** Check the bot can send in the event's channel (View Channel and Send
  Messages): a channel it cannot use is logged (`Event N: no channel to remind in`, or `the channel
  does not take the reminder`) and skipped, and the event goes on to its start. Nobody who answered
  Going or Maybe means no message. A reminder that runs after the start is not sent.
- **The card still shows buttons after the start.** The start job redraws the card; if Discord
  refused (`Could not update the card of event N`) the buttons stay, but a click is refused with "not
  taking answers any more" because the event is `started`.
- **Clicks say "This event does not exist any more".** The event was purged, or its host used
  `/forgetme` (that deletes the events they host).
- **`/event` says events need a database.** The pod runs without `DATABASE_URL`.
- **A job for an event shows as dead in `scheduled_jobs`.** `kind = 'event'` jobs are retried with
  back-off if Discord is down; one that keeps failing is kept dead for a week for debugging.

## Limits

25 open events per server, 10 per host, a start between a minute and a year ahead, a reminder lead of
up to 7 days, at most 5 reminder messages (about 360 people are pinged; a larger event logs how many
were not).
