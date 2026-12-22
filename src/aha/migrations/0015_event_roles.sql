-- Role pings for events (#201): the role whose members the reminder pings, and who the reminder
-- pings at all (the people who answered, the role, or both). Expand only: a new nullable column
-- and a new column with a constant default, both of which the previous release ignores.
ALTER TABLE events ADD COLUMN ping_role_id bigint;
ALTER TABLE events ADD COLUMN ping_mode text NOT NULL DEFAULT 'attendees'
    CHECK (ping_mode IN ('attendees', 'role', 'both'));
