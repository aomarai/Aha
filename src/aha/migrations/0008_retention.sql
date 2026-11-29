-- Retention sweeps (#224). Expand only: a looser check and a new index, both safe for the previous
-- release (it never inserts a job the old check would have refused, and ignores the index).
--
-- The daily 'retention_sweep' job belongs to no user and no server (it only deletes expired rows),
-- so the "a job must name a user or a guild" rule from 0002 gets one named exception. Any other
-- kind of job still has to name its owner. A later global job (a session clean-up) adds its kind
-- here, in its own migration, so the exception list stays reviewed.
ALTER TABLE scheduled_jobs DROP CONSTRAINT scheduled_jobs_check;
ALTER TABLE scheduled_jobs ADD CONSTRAINT scheduled_jobs_owner_check
    CHECK (user_id IS NOT NULL OR guild_id IS NOT NULL OR kind = 'retention_sweep');

-- The sweep deletes counters by age across all users; the primary key starts with user_id.
CREATE INDEX summarize_usage_day ON summarize_usage (day);
