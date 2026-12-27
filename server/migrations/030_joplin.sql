create table joplin_state (
 singleton number(1) primary key check (singleton=1), enabled number(1) default 0 not null,
 generation varchar2(32), last_mtime number(19) default 0 not null,
 last_seq number(19) default 0 not null, last_activity timestamp with time zone,
 user_agent varchar2(1000), last_scan timestamp with time zone,
 folder_id varchar2(32), derived_folder_id varchar2(32)
);
-- statement
insert into joplin_state(singleton) values(1);
-- statement
create table joplin_files (
 path varchar2(1024) primary key, parent_path varchar2(1024) not null,
 data blob, blob_sha256 char(64) references blobs(sha256), sha256 char(64) not null,
 byte_size number(19) not null, mtime_s number(19) not null, seq number(19) not null,
 deleted number(1) default 0 not null, item_type number(10), item_id varchar2(32),
 written_by varchar2(200), written_at timestamp with time zone default systimestamp not null
);
-- statement
create index joplin_listing_idx on joplin_files(parent_path,deleted,path);
-- statement
create table joplin_history (
 path varchar2(1024) not null, seq number(19) not null, data blob,
 blob_sha256 char(64) references blobs(sha256), sha256 char(64) not null,
 mtime_s number(19) not null, written_by varchar2(200),
 written_at timestamp with time zone not null,
 superseded_at timestamp with time zone default systimestamp not null,
 primary key(path,seq)
);
-- statement
create table joplin_catalog (
 item_id varchar2(32) primary key, item_type number(10) not null,
 item_data json not null, item_sha char(64) not null, resource_sha char(64) references blobs(sha256),
 deleted number(1) default 0 not null, dirty number(1) default 1 not null,
 origin varchar2(12) not null, actor varchar2(200), skip_reason varchar2(200),
 updated_at timestamp with time zone default systimestamp not null
);
-- statement
create index joplin_dirty_idx on joplin_catalog(dirty,item_id);
-- statement
create table joplin_links (
 item_id varchar2(32) primary key, source_id varchar2(26) unique references sources(id) on delete set null,
 provenance varchar2(12) default 'original' not null,
 ingest_sha char(64), content_key char(64), server_sha char(64),
 published_version number(10), published_deleted number(1) default 0 not null,
 client_owned number(1) default 0 not null
);
-- statement
create index joplin_notes_scan_idx on sources(kind,current_version,deleted_at);
