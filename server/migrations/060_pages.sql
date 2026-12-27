-- Page drafts and alias maps live in messages.content / messages.metadata, never HTML.
create table page_feedback (
 id varchar2(26) primary key,
 message_id varchar2(26) not null references messages(id) on delete cascade,
 block_key varchar2(200 char) not null,
 kind varchar2(12) not null check(kind in ('useful','wrong','followup')),
 note clob,
 actor varchar2(200 char) not null,
 created_at timestamp with time zone default systimestamp not null
);
-- statement
create index page_feedback_message_idx on page_feedback(message_id, id);
