create table knowledge_gap_vec_stage (
 embedding_set_id varchar2(26) not null references embedding_sets(id) on delete cascade,
 gap_id varchar2(26) not null references knowledge_gaps(id) on delete cascade,
 embedding vector(*, float32) not null,
 primary key(embedding_set_id, gap_id)
);
-- statement
create index knowledge_gap_stage_gap_idx on knowledge_gap_vec_stage(gap_id);
-- statement
comment on table knowledge_gap_vec_stage is 'glm:archive=exclude - resumable gap vectors';
