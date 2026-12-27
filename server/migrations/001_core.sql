-- Statements are separated ONLY by a line containing -- statement.
-- Semicolons inside PL/SQL are preserved. Do not add SQL*Plus slash terminators.
create table notebook (
 id varchar2(26) primary key,
 singleton number(1) default 1 not null constraint notebook_singleton_uk unique
 constraint notebook_singleton_ck check (singleton = 1),
 title varchar2(400 char) not null, description clob, icon varchar2(64 char),
 settings json default json('{}') not null,
 created_at timestamp with time zone default systimestamp not null,
 updated_at timestamp with time zone default systimestamp not null
);
-- statement
create table blobs (
 sha256 char(64) primary key, byte_size number(19) not null, media_type varchar2(255),
 data blob not null, created_at timestamp with time zone default systimestamp not null
);
-- statement
create table sources (
 id varchar2(26) primary key, kind varchar2(24) not null,
 provenance varchar2(12) default 'original' not null
 constraint sources_prov_ck check (provenance in ('original','derived')),
 title varchar2(1000 char), origin_uri varchar2(4000), media_type varchar2(255),
 status varchar2(16) default 'pending' not null
 constraint sources_status_ck check (status in ('pending','processing','ready','failed','archived')),
 status_detail varchar2(4000), current_version number(10),
 enabled number(1) default 1 not null constraint sources_enabled_ck check (enabled in (0,1)),
 refresh_policy json, last_checked_at timestamp with time zone,
 last_changed_at timestamp with time zone, metadata json default json('{}') not null,
 created_by varchar2(200 char),
 created_at timestamp with time zone default systimestamp not null,
 updated_at timestamp with time zone default systimestamp not null, deleted_at timestamp with time zone
);
-- statement
create table source_versions (
 source_id varchar2(26) not null references sources(id) on delete cascade,
 version number(10) not null, content_sha256 char(64) not null,
 raw_sha256 char(64) references blobs(sha256), extractor varchar2(64), text_content clob,
 structure json, char_count number(12), token_estimate number(12),
 created_at timestamp with time zone default systimestamp not null,
 constraint source_versions_pk primary key (source_id, version)
);
-- statement
create table chunks (
 id varchar2(26) primary key, source_id varchar2(26) not null, version number(10) not null,
 ordinal number(10) not null, is_current number(1) default 1 not null,
 text_content clob not null, heading_path varchar2(2000 char), page_from number(8), page_to number(8),
 char_start number(12) not null, char_end number(12) not null, token_estimate number(8), anchor json,
 created_at timestamp with time zone default systimestamp not null,
 constraint chunks_sv_fk foreign key (source_id, version)
 references source_versions(source_id, version) on delete cascade,
 constraint chunks_ord_uk unique (source_id, version, ordinal),
 constraint chunks_range_ck check (char_start >= 0 and char_end >= char_start),
 constraint chunks_current_ck check (is_current in (0,1))
);
-- statement
begin
 for r in (select pre_name from ctx_user_preferences where pre_name = 'GLM_LEXER') loop
  return;
 end loop;
 ctx_ddl.create_preference('GLM_LEXER','WORLD_LEXER');
end;
-- statement
create index chunks_text_idx on chunks(text_content) indextype is ctxsys.context
 parameters ('LEXER GLM_LEXER SYNC (ON COMMIT)');
-- statement
create table embedding_sets (
 id varchar2(26) primary key, provider varchar2(64) not null, model varchar2(128) not null,
 dims number(6) not null constraint embedding_dims_ck check (dims between 1 and 65535),
 distance varchar2(16) default 'COSINE' not null constraint embedding_distance_ck check (distance='COSINE'),
 params json default json('{}') not null, table_name varchar2(128) not null unique,
 lifecycle varchar2(16) default 'ready' not null
 constraint embedding_lifecycle_ck check (lifecycle in ('ready','dropping')),
 is_active number(1) default 0 not null,
 constraint embedding_active_ck check (is_active in (0,1) and (is_active=0 or lifecycle='ready')),
 created_at timestamp with time zone default systimestamp not null
);
-- statement
create unique index embedding_one_active on embedding_sets(case when is_active=1 then 1 end);
-- statement
create table jobs (
 id varchar2(26) primary key, kind varchar2(100) not null, payload json default json('{}') not null,
 state varchar2(16) default 'queued' not null
 constraint jobs_state_ck check (state in ('queued','running','succeeded','failed','cancelled')),
 priority number(10) default 0 not null, run_after timestamp with time zone default systimestamp not null,
 attempts number(10) default 0 not null, max_attempts number(10) default 3 not null,
 locked_by varchar2(200), lease_until timestamp with time zone,
 progress json default json('{}') not null, result json, last_error clob,
 dedupe_key varchar2(400), created_by varchar2(200 char),
 created_at timestamp with time zone default systimestamp not null,
 started_at timestamp with time zone, finished_at timestamp with time zone,
 constraint jobs_attempts_ck check (attempts >= 0 and max_attempts > 0)
);
-- statement
create unique index jobs_dedupe_uk on jobs(
 case when state in ('queued','running') then dedupe_key end);
-- statement
create index jobs_claim_idx on jobs(state, run_after, priority);
-- statement
create table schedules (
 id varchar2(26) primary key, kind varchar2(100) not null, name varchar2(200) not null unique,
 spec json not null, payload json default json('{}') not null,
 enabled number(1) default 1 not null constraint schedules_enabled_ck check (enabled in (0,1)),
 next_run_at timestamp with time zone not null, last_run_at timestamp with time zone,
 last_job_id varchar2(26) references jobs(id)
);
-- statement
create index schedules_due_idx on schedules(enabled,next_run_at);
-- statement
create table access_tokens (
 id varchar2(26) primary key, name varchar2(200 char) not null, token_hash char(64) not null unique,
 scopes json not null, created_at timestamp with time zone default systimestamp not null,
 last_used_at timestamp with time zone, expires_at timestamp with time zone,
 revoked_at timestamp with time zone
);
-- statement
create table audit_log (
 id varchar2(26) primary key, at timestamp with time zone default systimestamp not null,
 actor varchar2(200 char) not null, action varchar2(200) not null,
 target_kind varchar2(100), target_id varchar2(128), detail json default json('{}') not null
);
-- statement
create or replace trigger audit_log_immutable
 before update or delete on audit_log
begin
 raise_application_error(-20001, 'audit_log is append-only');
end;
