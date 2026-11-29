-- Warning expiry and opt-in escalation (#235). Expand only: one defaulted column and one new
-- table, ignored by the previous release.
--
-- A warning counts as active for the server's chosen number of days (default 90); after that its
-- case is flipped to 'expired' by the daily clean-up (the count itself ignores a warning past its
-- expires_at at once). Escalation is OFF until an admin sets rules: a server with no rows here
-- never has Aha act on its own.
ALTER TABLE guild_settings
    ADD COLUMN warn_expiry_days integer NOT NULL DEFAULT 90
    CHECK (warn_expiry_days BETWEEN 7 AND 365);

CREATE TABLE mod_escalation_rules (
    guild_id   bigint   NOT NULL,
    -- Active warnings that bring Aha to act. Thresholds are unique per server.
    threshold  smallint NOT NULL CHECK (threshold BETWEEN 1 AND 99),
    action     text     NOT NULL CHECK (action IN ('timeout', 'kick', 'ban')),
    -- The length of a timeout (required) or a temporary ban (NULL: permanent); none for a kick.
    duration_s integer  CHECK (duration_s > 0),
    PRIMARY KEY (guild_id, threshold),
    CHECK ((action = 'timeout' AND duration_s IS NOT NULL)
           OR action = 'ban'
           OR (action = 'kick' AND duration_s IS NULL))
);
