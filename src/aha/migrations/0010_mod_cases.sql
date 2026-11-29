-- Moderation case records (#231). Expand only: two new tables and one defaulted column, all
-- ignored by the previous release.
--
-- A case is a note about something a moderator did; Discord stays the system of record for the
-- sanction itself (a ban is Discord's ban, a timeout is communication_disabled_until), so deleting
-- a case never lifts one. Numbers are per server and gapless: mod_case_counters is bumped in the
-- same transaction as the insert.
CREATE TABLE mod_case_counters (
    guild_id  bigint  PRIMARY KEY,
    last_case integer NOT NULL
);

CREATE TABLE mod_cases (
    guild_id       bigint      NOT NULL,
    case_no        integer     NOT NULL,
    action         text        NOT NULL CHECK (action IN (
        'warn', 'note', 'timeout', 'untimeout', 'kick', 'softban', 'ban', 'unban', 'purge',
        'lock', 'unlock', 'role_add', 'role_remove', 'nick')),
    -- NULL for channel actions (purge, lock).
    target_id      bigint,
    -- NULL after the moderator used /forgetme: the case stays for the server, without their id.
    moderator_id   bigint,
    reason         text        NOT NULL DEFAULT '' CHECK (char_length(reason) <= 512),
    duration_s     integer     CHECK (duration_s > 0),
    -- End of a timeout or temporary ban; the expiry of a warning (#235).
    expires_at     timestamptz,
    status         text        NOT NULL DEFAULT 'active'
                   CHECK (status IN ('active', 'expired', 'revoked')),
    source         text        NOT NULL DEFAULT 'command'
                   CHECK (source IN ('command', 'native', 'automod', 'escalation')),
    -- Where it happened (purge, lock), not where it was typed.
    channel_id     bigint,
    -- The Discord audit log entry a native action was captured from: the dedupe key.
    audit_entry_id bigint,
    -- The mod-log post, so a changed reason can edit it.
    log_message_id bigint,
    -- The live unban or expiry job, if any.
    job_id         bigint,
    created_at     timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (guild_id, case_no)
);

CREATE INDEX mod_cases_target ON mod_cases (guild_id, target_id, created_at DESC);
CREATE INDEX mod_cases_target_user ON mod_cases (target_id) WHERE target_id IS NOT NULL;
CREATE INDEX mod_cases_moderator ON mod_cases (moderator_id) WHERE moderator_id IS NOT NULL;
CREATE UNIQUE INDEX mod_cases_audit
    ON mod_cases (guild_id, audit_entry_id) WHERE audit_entry_id IS NOT NULL;
CREATE INDEX mod_cases_created ON mod_cases (created_at);

-- How long a server keeps its cases (Terms 5b: delete when no longer necessary).
ALTER TABLE guild_settings
    ADD COLUMN mod_retention_days integer NOT NULL DEFAULT 365
    CHECK (mod_retention_days BETWEEN 30 AND 730);
