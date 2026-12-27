create table learn_watches (
 id varchar2(26) primary key, kind varchar2(16) not null,
 config json not null, enabled number(1) default 1 not null,
 next_check_at timestamp with time zone default systimestamp not null,
 last_checked_at timestamp with time zone, last_error varchar2(1000),
 failures number default 0 not null, created_at timestamp with time zone default systimestamp not null,
 constraint learn_watch_kind_ck check (kind in ('url','feed','query','sitemap','sources'))
);
-- statement
create table knowledge_gaps (
 id varchar2(26) primary key, question clob not null, description clob,
 embedding vector(*, float32), embedding_set_id varchar2(26),
 asked_count number default 1 not null, last_asked_at timestamp with time zone not null,
 state varchar2(16) default 'open' not null,
 resolved_source_id varchar2(26), searched_at timestamp with time zone,
 provenance varchar2(12) default 'derived' not null check(provenance='derived'),
 created_at timestamp with time zone default systimestamp not null,
 constraint learn_gap_state_ck check(state in ('open','searching','candidates','resolved','dismissed'))
);
-- statement
create table learn_gap_messages (
 message_id varchar2(26) primary key, gap_id varchar2(26) not null references knowledge_gaps(id)
);
-- statement
create table learn_inbox (
 id varchar2(26) primary key, url varchar2(4000) not null, url_hash char(64) not null unique,
 title varchar2(1000 char), snippet clob, reason varchar2(1000 char),
 watch_id varchar2(26) references learn_watches(id) on delete set null,
 gap_id varchar2(26) references knowledge_gaps(id), origin varchar2(16) not null,
 relevance binary_double default 0 not null, content_sha256 char(64),
 state varchar2(16) default 'new' not null,
 source_id varchar2(26) references sources(id) on delete set null,
 job_id varchar2(26), last_error varchar2(1000),
 created_at timestamp with time zone default systimestamp not null,
 updated_at timestamp with time zone default systimestamp not null,
 constraint learn_inbox_state_ck check(state in ('new','accepted','rejected','expired'))
);
-- statement
create index learn_inbox_state_idx on learn_inbox(state,id);
-- statement
create table learn_http (
 url_hash char(64) primary key, etag varchar2(1000), last_modified varchar2(1000),
 raw_sha256 char(64), media_type varchar2(255), final_url varchar2(4000),
 checked_at timestamp with time zone default systimestamp not null
);
-- statement
create table learn_daily (
 day_key varchar2(10) primary key, usage json default json('{}') not null
);
-- statement
create table learn_runs (
 id varchar2(26) primary key, request_job_id varchar2(26) not null unique,
 state varchar2(16) default 'running' not null,
 stage number default 0 not null, policy json not null, options json not null,
 report json default json('{}') not null, digest_source_id varchar2(26),
 started_at timestamp with time zone default systimestamp not null,
 finished_at timestamp with time zone,
 constraint learn_run_state_ck check(state in ('running','completed','budget','failed','dry_run'))
);
-- statement
create unique index learn_one_running_idx on learn_runs(case when state='running' then 1 end);
-- statement
create table learn_checkpoints (
 owner_id varchar2(26) not null, operation_key varchar2(200) not null,
 result json not null, primary key(owner_id,operation_key)
);
-- statement
create table learn_guides (
 source_id varchar2(26) not null, version number(10) not null,
 body json not null, provenance varchar2(12) default 'derived' not null check(provenance='derived'),
 created_at timestamp with time zone default systimestamp not null,
 primary key(source_id,version), foreign key(source_id,version)
 references source_versions(source_id,version) on delete cascade
);
-- statement
create table learn_overview (
 id varchar2(26) primary key, fingerprint char(64) not null, source_count number not null,
 body json not null, provenance varchar2(12) default 'derived' not null check(provenance='derived'),
 created_at timestamp with time zone default systimestamp not null
);
-- statement
create table learn_questions (
 id varchar2(26) primary key, chunk_id varchar2(26) not null unique
 references chunks(id) on delete cascade, question clob not null, answer_text clob not null,
 provenance varchar2(12) default 'derived' not null check(provenance='derived'),
 created_at timestamp with time zone default systimestamp not null
);
-- statement
create table learn_quality (
 id varchar2(26) primary key, run_id varchar2(26) not null unique references learn_runs(id),
 embedding_set_id varchar2(26) not null, question_ids json not null,
 sample_size number not null, k number not null, recall binary_double not null,
 mrr binary_double not null, alert number(1) default 0 not null,
 created_at timestamp with time zone default systimestamp not null
);
-- statement
create table learn_guide_parts (
 source_id varchar2(26) not null, version number(10) not null, part_number number not null,
 body json not null, provenance varchar2(12) default 'derived' not null check(provenance='derived'),
 primary key(source_id,version,part_number), foreign key(source_id,version)
 references source_versions(source_id,version) on delete cascade
);
-- statement
create table learn_guide_reductions (
 source_id varchar2(26) not null, version number(10) not null,
 tree_level number not null, batch_number number not null, summary clob not null,
 provenance varchar2(12) default 'derived' not null check(provenance='derived'),
 primary key(source_id,version,tree_level,batch_number), foreign key(source_id,version)
 references source_versions(source_id,version) on delete cascade
);
