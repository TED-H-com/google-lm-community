-- Keep the original digest even after its foreign-key reference is released.
alter table source_versions add (raw_content_sha256 varchar2(64));
-- statement
update source_versions set raw_content_sha256=raw_sha256 where raw_sha256 is not null;
-- statement
-- Install maintenance for existing notebooks too, before any new ingestion request.
insert into schedules(id,name,kind,spec,payload,enabled,next_run_at)
select '01KAR000000000000000000013','ingest.maintain','ingest.maintain',
       JSON('{"daily_at":"03:30"}'),JSON('{}'),1,systimestamp+interval '1' day
from dual where not exists(select 1 from schedules where name='ingest.maintain');
