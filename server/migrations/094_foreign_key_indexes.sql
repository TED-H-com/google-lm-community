-- Child-side indexes prevent whole-child scans/locks when parents are deleted.
-- The dictionary regression test covers future feature tables and dynamic vector tables.
create index ops_fk_source_raw on source_versions(raw_sha256);
-- statement
create index ops_fk_schedule_job on schedules(last_job_id);
-- statement
create index ops_fk_dav_blob on joplin_files(blob_sha256);
-- statement
create index ops_fk_dav_history_blob on joplin_history(blob_sha256);
-- statement
create index ops_fk_dav_resource on joplin_catalog(resource_sha);
-- statement
create index ops_fk_channel_thread on channel_bindings(thread_id);
-- statement
create index ops_fk_gap_message on learn_gap_messages(gap_id);
-- statement
create index ops_fk_inbox_gap on learn_inbox(gap_id);
-- statement
create index ops_fk_inbox_source on learn_inbox(source_id);
