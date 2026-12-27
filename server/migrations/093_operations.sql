-- One bounded row per notebook; the worker updates it at most once per minute.
create table ops_worker (
 singleton number(1) primary key constraint ops_worker_singleton_ck check (singleton=1),
 seen_at timestamp with time zone,
 worker_id varchar2(200)
);
-- statement
insert into ops_worker(singleton) values(1);
