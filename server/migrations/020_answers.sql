create table threads (
 id varchar2(26) primary key, title varchar2(400 char) not null,
 created_at timestamp with time zone default systimestamp not null,
 updated_at timestamp with time zone default systimestamp not null
);
-- statement
create index threads_activity_idx on threads(updated_at desc,id desc);
-- statement
create table messages (
 id varchar2(26) primary key, thread_id varchar2(26) not null references threads(id) on delete cascade,
 role varchar2(12) not null check(role in ('user','assistant')), content clob,
 status varchar2(12) not null check(status in ('completed','streaming','failed','cancelled')),
 metadata json default json('{}') not null,
 created_at timestamp with time zone default systimestamp not null
);
-- statement
create index messages_thread_idx on messages(thread_id,id);
-- statement
create unique index messages_one_stream_idx on messages(
 case when status='streaming' then thread_id end);
-- statement
create table message_citations (
 message_id varchar2(26) not null references messages(id) on delete cascade,
 marker number(8) not null, source_id varchar2(26) not null, chunk_id varchar2(26) not null,
 snapshot json not null, primary key(message_id,marker)
);
-- statement
create table retrieval_traces (
 message_id varchar2(26) primary key references messages(id) on delete cascade,
 trace json not null
);
