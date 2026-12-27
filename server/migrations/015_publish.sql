-- Publisher DDL is replayable even if interrupted after Oracle commits a step.
begin
 execute immediate q'[create table publish_producers (
 id varchar2(26) primary key,
 name varchar2(64) not null unique,
 max_stored_bytes number(19) default 2147483648 not null
 constraint publish_producer_bytes_ck check (max_stored_bytes > 0),
 created_at timestamp with time zone default systimestamp not null
)]';
exception when others then
 if sqlcode <> -955 then raise; end if;
end;
-- statement
begin
 execute immediate q'[alter table access_tokens add (producer_id varchar2(26) references publish_producers(id))]';
exception when others then
 if sqlcode <> -1430 then raise; end if;
end;
-- statement
begin
 execute immediate q'[create index access_tokens_producer_idx on access_tokens(producer_id)]';
exception when others then
 if sqlcode <> -955 then raise; end if;
end;
-- statement
create or replace trigger access_tokens_ingest_scope
 before insert or update of scopes,producer_id on access_tokens for each row
declare
 total number;
 ingest_count number;
begin
 select count(*),coalesce(sum(case when scope='ingest' then 1 else 0 end),0)
 into total,ingest_count
 from json_table(:new.scopes, '$[*]' columns(scope varchar2(64) path '$'));
 if (ingest_count > 0 and (total <> 1 or :new.producer_id is null))
    or (ingest_count = 0 and :new.producer_id is not null) then
  raise_application_error(-20015, 'ingest requires an exclusive scope and a producer');
 end if;
end;
-- statement
begin
 execute immediate q'[create table publish_documents (
 id varchar2(26) primary key,
 producer_id varchar2(26) not null references publish_producers(id),
 doc_key varchar2(200) not null,
 revision number(10) default 0 not null,
 source_id varchar2(26) references sources(id) on delete set null,
 hold_reason varchar2(24),
 replay_allowed number(1) default 1 not null,
 next_enabled number(1) default 1 not null,
 constraint publish_document_key_uk unique(producer_id,doc_key),
 constraint publish_hold_ck check (hold_reason in ('owner_modified','owner_deleted')),
 constraint publish_replay_ck check (replay_allowed in (0,1))
)]';
exception when others then
 if sqlcode <> -955 then raise; end if;
end;
-- statement
begin
 execute immediate q'[create index publish_document_source_idx on publish_documents(source_id)]';
exception when others then
 if sqlcode <> -955 then raise; end if;
end;
-- statement
begin
 execute immediate q'[alter table sources add (
 publisher_document_id varchar2(26) references publish_documents(id)
)]';
exception when others then
 if sqlcode <> -1430 then raise; end if;
end;
-- statement
begin
 execute immediate q'[create index sources_publisher_idx on sources(publisher_document_id)]';
exception when others then
 if sqlcode <> -955 then raise; end if;
end;
-- statement
begin
 execute immediate q'[create table publish_receipts (
 id varchar2(26) primary key,
 document_id varchar2(26) not null references publish_documents(id),
 revision number(10) not null,
 operation varchar2(12) not null,
 fingerprint char(64),
 declaration json default json('{}') not null,
 job_id varchar2(26) references jobs(id) on delete set null,
 source_id varchar2(26) references sources(id) on delete set null,
 evidence_version number(10),
 state varchar2(16) default 'queued' not null,
 failure_code varchar2(32),
 created_at timestamp with time zone default systimestamp not null,
 constraint publish_receipt_revision_uk unique(document_id,revision),
 constraint publish_receipt_job_uk unique(job_id),
 constraint publish_operation_ck check (operation in ('put','retract')),
 constraint publish_state_ck check
  (state in ('queued','ready','failed','cancelled','retracted'))
)]';
exception when others then
 if sqlcode <> -955 then raise; end if;
end;
-- statement
begin
 execute immediate q'[create index publish_receipt_source_idx on publish_receipts(source_id)]';
exception when others then
 if sqlcode <> -955 then raise; end if;
end;
