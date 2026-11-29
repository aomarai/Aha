-- The mod log and capture of moderation done in Discord's own interface (#234). Expand only: two
-- columns, ignored by the previous release.
--
-- mod_log_channel_id is a staff channel where each case is posted; it is separate from
-- log_channel_id, which is for the bot's own notices. mod_capture lets a server opt out of recording
-- bans, kicks and timeouts made outside Aha (it only matters once a mod log is configured).
ALTER TABLE guild_settings
    ADD COLUMN mod_log_channel_id bigint,
    ADD COLUMN mod_capture boolean NOT NULL DEFAULT true;
