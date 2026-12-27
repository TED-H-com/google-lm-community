-- Unmatched grounded messages are observed too, so they cannot starve newer ones.
alter table learn_gap_messages modify (gap_id null);
-- statement
create table learn_schedule_state (
 id number(1) primary key check(id=1),
 failures number default 0 not null,
 paused number(1) default 0 not null check(paused in (0,1)),
 last_error clob
);
-- statement
insert into learn_schedule_state(id) values(1);
-- statement
alter table learn_watches modify (last_error varchar2(1000 char));
-- statement
alter table learn_inbox modify (last_error varchar2(1000 char), entry_id varchar2(1000 char));
-- statement
alter table knowledge_gaps modify (last_error varchar2(1000 char));
