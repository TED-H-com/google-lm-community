-- Only rows recorded when initialization creates them can be ignored by restore preflight.
create table archive_seed_rows (
 table_name varchar2(128) not null,
 key_column varchar2(128) not null,
 key_value varchar2(128) not null,
 digest char(64) not null,
 primary key(table_name, key_column, key_value)
);
-- statement
comment on table archive_seed_rows is 'glm:archive=exclude - initialization row identities';
