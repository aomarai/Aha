-- Event sign-ups (/event): an event posted in a channel, and who answered it. The reminder, start
-- and purge steps are scheduled_jobs rows (kind 'event') referenced by job_id; advancing the chain
-- is a compare-and-swap on job_id, so a redelivered job can never start a second chain.
-- Expand only: new tables, which the previous release ignores.
CREATE TABLE events (
    id          bigserial PRIMARY KEY,
    guild_id    bigint      NOT NULL,
    channel_id  bigint      NOT NULL,
    -- NULL until the event message is posted (and if posting failed).
    message_id  bigint,
    host_id     bigint      NOT NULL,
    title       text        NOT NULL CHECK (title <> '' AND char_length(title) <= 100),
    description text        NOT NULL DEFAULT '' CHECK (char_length(description) <= 1000),
    starts_at   timestamptz NOT NULL,
    -- How long before the start the reminder goes out.
    lead_seconds integer    NOT NULL DEFAULT 3600 CHECK (lead_seconds BETWEEN 0 AND 604800),
    status      text        NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'cancelled', 'started')),
    locale      text        NOT NULL DEFAULT 'en-US',
    -- The live scheduled_jobs row of the next step, or NULL once the chain ended.
    job_id      bigint,
    created_at  timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX events_guild ON events (guild_id, starts_at);
CREATE INDEX events_host ON events (host_id);
CREATE INDEX events_open ON events (starts_at) WHERE status = 'open';

CREATE TABLE event_rsvps (
    event_id   bigint   NOT NULL REFERENCES events (id) ON DELETE CASCADE,
    user_id    bigint   NOT NULL,
    response   text     NOT NULL CHECK (response IN ('going', 'maybe', 'no')),
    -- Extra people the user brings (only meaningful for 'going').
    guests     smallint NOT NULL DEFAULT 0 CHECK (guests BETWEEN 0 AND 9),
    note       text     NOT NULL DEFAULT '' CHECK (char_length(note) <= 200),
    updated_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (event_id, user_id)
);

CREATE INDEX event_rsvps_user ON event_rsvps (user_id);
