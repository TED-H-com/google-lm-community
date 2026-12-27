-- A pending ingest can finish without rebuilding passages. Keep the first caller
-- requesting a rebuild with that request, across worker retries and restarts.
alter table source_ingest_requests add (reprocess_by varchar2(200 char));
