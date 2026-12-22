-- Editing events (/editevent, #200): the IANA zone the host typed, so the edit form can be
-- prefilled in the event's own timezone, and a version for optimistic concurrency, so two people
-- editing at once cannot silently overwrite each other. Expand only: a new nullable column and a
-- new column with a constant default, both of which the previous release ignores.
ALTER TABLE events ADD COLUMN zone text;
ALTER TABLE events ADD COLUMN version integer NOT NULL DEFAULT 0;
