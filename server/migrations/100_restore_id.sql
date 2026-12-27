-- Durable ULID of the last completed restore of this notebook database.
-- Replayable because ARCHIVE_FENCE survives drop_schema when a restore replays migrations.
begin
 execute immediate 'alter table archive_fence add (restore_id varchar2(26))';
exception when others then
 if sqlcode <> -1430 then raise; end if;
end;
