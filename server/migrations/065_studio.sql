create table artifacts (
 id varchar2(26) primary key, kind varchar2(40) not null, title varchar2(400 char) not null,
 language varchar2(20) not null, parameters json not null,
 state varchar2(16) default 'queued' not null,
 provenance varchar2(12) default 'derived' not null check (provenance='derived'),
 content json default json('{}') not null, markdown clob, citations json default json('[]') not null,
 accounting json default json('{}') not null, job_id varchar2(26) references jobs(id),
 origin_key varchar2(100) unique, note_source_id varchar2(26),
 created_at timestamp with time zone default systimestamp not null,
 updated_at timestamp with time zone default systimestamp not null,
 constraint artifacts_state_ck check (state in ('queued','running','ready','failed','cancelled'))
);
-- statement
create table studio_steps (
 artifact_id varchar2(26) not null references artifacts(id) on delete cascade,
 step_key varchar2(120) not null, content json not null,
 blob_sha256 char(64) references blobs(sha256),
 created_at timestamp with time zone default systimestamp not null,
 constraint studio_steps_pk primary key (artifact_id,step_key)
);
-- statement
create table studio_templates (
 id varchar2(26) primary key, title varchar2(400 char) not null, instruction clob not null,
 created_at timestamp with time zone default systimestamp not null
);
-- statement
create table studio_feed (
 singleton number(1) primary key check (singleton=1), secret varchar2(128) not null,
 created_at timestamp with time zone default systimestamp not null
);
