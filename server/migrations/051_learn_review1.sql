alter table learn_watches add (cursor_state json default json('{}') not null);
-- statement
alter table knowledge_gaps add (
 search_attempts number default 0 not null,
 source_added_at timestamp with time zone,
 last_error varchar2(1000)
);
-- statement
alter table knowledge_gaps drop constraint learn_gap_state_ck;
-- statement
alter table knowledge_gaps add constraint learn_gap_state_ck
 check(state in ('open','searching','candidates','source_added','answered','resolved','dismissed'));
-- statement
alter table learn_inbox add (entry_id varchar2(1000));
-- statement
create index learn_inbox_watch_entry_idx on learn_inbox(watch_id, entry_id);
-- statement
alter table learn_checkpoints add (updated_at timestamp with time zone default systimestamp not null);
-- statement
alter table learn_guides add (last_error clob);
-- statement
alter table learn_guide_parts add (char_start number(12), char_end number(12), last_error clob);
-- statement
alter table learn_questions add (
 source_id varchar2(26),
 version number(10),
 char_start number(12),
 char_end number(12),
 text_sha256 char(64),
 retired_reason varchar2(200),
 last_error clob
);
-- statement
update learn_questions q set (source_id, version, char_start, char_end) = (
 select c.source_id, c.version, c.char_start, c.char_end
 from chunks c where c.id = q.chunk_id
) where q.source_id is null;
-- statement
begin
 for r in (
  select distinct c.constraint_name from user_constraints c
  join user_cons_columns col on col.constraint_name = c.constraint_name
  where c.table_name = 'LEARN_QUESTIONS' and col.column_name = 'CHUNK_ID'
  and c.constraint_type in ('R', 'U', 'C')
 ) loop
  execute immediate 'alter table learn_questions drop constraint ' || r.constraint_name;
 end loop;
end;
-- statement
alter table learn_questions add constraint learn_questions_source_fk
 foreign key (source_id) references sources(id) on delete cascade;
-- statement
create unique index learn_questions_range_uk
 on learn_questions(source_id, version, char_start, char_end);
