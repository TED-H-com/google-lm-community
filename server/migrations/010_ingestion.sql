-- The enqueue seam serializes requests by locking the source, then updates this fence.
alter table sources add (latest_ingest_job varchar2(26));
-- statement
create table source_ingest_requests (
 job_id varchar2(26) primary key references jobs(id) on delete cascade,
 source_id varchar2(26) not null references sources(id) on delete cascade,
 raw_sha256 char(64) references blobs(sha256)
);
-- statement
create index source_ingest_source_idx on source_ingest_requests(source_id);
-- statement
create index source_ingest_raw_idx on source_ingest_requests(raw_sha256);
