-- Retention is explicitly enabled after the operator verifies a backup.
-- No schedule or existing data is changed by this migration.
create index jobs_retention_idx on jobs(state, finished_at, id);
