-- Moderation commands (#232). Expand only: one new table and two defaulted columns, all ignored
-- by the previous release.
--
-- A kick, ban or softban asks for confirmation first. The confirm button's custom_id has no room
-- for the reason, so the request waits here under a random nonce: deleted when the button is used
-- (taking it is one DELETE ... RETURNING, so a double click acts once) and by the daily sweep once
-- it has expired. It holds user ids and the typed reason, so it is in the data inventory and both
-- purges.
CREATE TABLE mod_pending (
    nonce          text        PRIMARY KEY,
    guild_id       bigint      NOT NULL,
    actor_id       bigint      NOT NULL,
    target_id      bigint      NOT NULL,
    action         text        NOT NULL CHECK (action IN ('kick', 'ban', 'softban')),
    reason         text        NOT NULL DEFAULT '' CHECK (char_length(reason) <= 512),
    duration_s     integer     CHECK (duration_s > 0),
    delete_seconds integer     NOT NULL DEFAULT 0 CHECK (delete_seconds BETWEEN 0 AND 604800),
    expires_at     timestamptz NOT NULL
);

CREATE INDEX mod_pending_expires ON mod_pending (expires_at);
CREATE INDEX mod_pending_guild ON mod_pending (guild_id);
CREATE INDEX mod_pending_actor ON mod_pending (actor_id);
CREATE INDEX mod_pending_target ON mod_pending (target_id);

-- Server choices: send the person a message when they are sanctioned, and require a reason for
-- kick, ban and softban.
ALTER TABLE guild_settings
    ADD COLUMN mod_dm boolean NOT NULL DEFAULT true,
    ADD COLUMN mod_require_reason boolean NOT NULL DEFAULT true;
