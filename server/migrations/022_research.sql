-- Owner-only conversations. All foreign locators are inert JSON inside the answer
-- snapshot. Nothing in this schema joins a source, including one in this notebook.
create table research_threads (
 id varchar2(26) primary key, title varchar2(400 char) not null,
 selection json not null,
 created_at timestamp with time zone default systimestamp not null,
 updated_at timestamp with time zone default systimestamp not null
);
-- statement
create index research_activity_idx on research_threads(updated_at desc,id desc);
-- statement
-- Restore interrupts a writer and clears its deadline in the same update.
-- Keep it outside the automatic lease_until reset in the archive catalog.
create table research_messages (
 id varchar2(26) primary key,
 thread_id varchar2(26) not null references research_threads(id) on delete cascade,
 role varchar2(12) not null check(role in ('user','assistant')), content clob,
 status varchar2(12) not null check(status in ('completed','streaming','failed','cancelled')),
 metadata json not null, generation_deadline timestamp with time zone,
 created_at timestamp with time zone default systimestamp not null,
 constraint research_lease_ck check(status!='streaming' or (role='assistant' and generation_deadline is not null))
);
-- statement
create index research_thread_idx on research_messages(thread_id,id);
-- statement
create unique index research_one_stream_idx on research_messages(
 case when status='streaming' then thread_id end);
