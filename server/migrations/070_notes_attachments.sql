-- Attachments belong to the notebook, not the source catalogue. Independent BLOBs
-- avoid coupling their lifetime to ingestion/Joplin content-addressed blob cleanup.
create table note_attachments (
 id varchar2(26) primary key,
 filename varchar2(1000) not null,
 media_type varchar2(255) not null,
 byte_size number not null,
 data blob not null,
 created_at timestamp with time zone default systimestamp not null
);
-- statement
-- A caller-generated creation key makes retrying a new autosave idempotent.
create unique index notes_create_key_idx on sources (
 json_value(metadata, '$.notes_create_key' returning varchar2(64))
);
