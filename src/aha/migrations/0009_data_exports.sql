-- /mydata (#225): when a user last exported their data, so "one export per hour" holds on every
-- pod. Expand only: a new table, which the previous release ignores. One row per user, deleted by
-- /forgetme and by the daily retention sweep a day after it stopped mattering.
CREATE TABLE data_exports (
    user_id bigint      PRIMARY KEY,
    last_at timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX data_exports_last_at ON data_exports (last_at);
