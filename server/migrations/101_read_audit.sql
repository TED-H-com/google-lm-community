-- Independent of the append-only write log and of token/source lifetimes.
begin
 execute immediate q'[create table read_audit (
 id varchar2(26) primary key,
 created_at timestamp with time zone default systimestamp not null,
 principal varchar2(5) not null check (principal in ('owner','token')),
 token_name varchar2(200 char),
 token_id varchar2(26),
 surface varchar2(10) not null check (surface in ('mcp_named','mcp_global','mcp_stdio')),
 operation varchar2(64) not null,
 source_ids json not null,
 source_count number(12) not null,
 outcome varchar2(128) not null,
 traceparent varchar2(55),
 client_name_unverified varchar2(200 char),
 protocol_version varchar2(32),
 constraint read_audit_actor_ck check (
   (principal='owner' and token_id is null and token_name is null) or
   (principal='token' and token_id is not null and token_name is not null))
)]';
exception when others then
 if sqlcode <> -955 then raise; end if;
end;
-- statement
begin
 execute immediate 'create index read_audit_created_idx on read_audit(created_at)';
exception when others then
 if sqlcode <> -955 then raise; end if;
end;
