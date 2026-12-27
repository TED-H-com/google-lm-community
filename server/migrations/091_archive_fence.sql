-- Survives restore: old operations must never write into a new incarnation.
create table if not exists archive_fence (
 singleton number(1) default 1 primary key check (singleton=1),
 generation varchar2(32) not null,
 closed number(1) default 0 not null check (closed in (0,1))
);
-- statement
comment on table archive_fence is 'glm:archive=exclude - persistent restore write fence';
-- statement
insert into archive_fence (singleton,generation)
select 1, rawtohex(sys_guid()) from dual where not exists (select 1 from archive_fence);
