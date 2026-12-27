-- Notebook archives (glm.archive). Both tables are bookkeeping that lives in the notebook
-- database but is never part of an archive: their comments carry glm:archive=exclude.
-- Statements are idempotent because a restore rebuilds the schema around ARCHIVE_RESTORE.
--
-- ARCHIVE_RESTORE holds the "restore incomplete" mark while a restore rebuilds this notebook.
create table if not exists archive_restore (
 singleton number(1) default 1 not null primary key constraint archive_restore_ck check (singleton = 1),
 restore_id varchar2(26) not null,
 state varchar2(16) not null constraint archive_restore_state_ck
  check (state in ('restoring','failed','migrating')),
 phase varchar2(32),
 actor varchar2(200 char),
 archive json default json('{}') not null,
 target json default json('{}') not null,
 progress json default json('{}') not null,
 error clob,
 started_at timestamp with time zone default systimestamp not null,
 updated_at timestamp with time zone default systimestamp not null
);
-- statement
comment on table archive_restore is 'glm:archive=exclude - restore-in-progress mark'
-- statement
-- An export commits one update here and reads the row's commit SCN (ORA_ROWSCN with
-- ROWDEPENDENCIES): every table is then read AS OF that SCN, without an open transaction.
create table if not exists archive_clock (
 singleton number(1) default 1 not null primary key constraint archive_clock_ck check (singleton = 1),
 tick number(19) default 0 not null
) rowdependencies;
-- statement
comment on table archive_clock is 'glm:archive=exclude - snapshot clock for consistent exports'
-- statement
insert into archive_clock (singleton, tick)
select 1, 0 from dual where not exists (select 1 from archive_clock);
-- statement
-- Credential material: `glm archive export --without-credentials` leaves these rows out.
comment on table access_tokens is 'glm:archive=credential - bearer token hashes'
