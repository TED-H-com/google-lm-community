-- Terminal worker failures must not strand an inbox forever, even after a DB outage.
insert into schedules(id,name,kind,spec,payload,enabled,next_run_at)
select '01KAR000000000000000000047','channel.reconcile','channel.reconcile',
       JSON('{"interval_seconds":300}'),JSON('{}'),1,systimestamp+interval '5' minute
from dual where not exists(select 1 from schedules where name='channel.reconcile');
