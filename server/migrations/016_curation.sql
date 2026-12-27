-- 016_curation.sql: approval of derived sources and producer attestation capability.
-- Each DDL block is replayable because Oracle commits DDL before step recording.

declare
begin
  execute immediate 'alter table publish_producers add (
    can_attest number(1) default 0 not null
      constraint publish_producers_attest_ck check (can_attest in (0, 1))
  )';
exception when others then
  if sqlcode not in (-1430, -2264, -942) then raise; end if;
end;
-- statement
declare
begin
  execute immediate 'alter table sources add (
    approved_version number(10),
    approved_at timestamp with time zone,
    approved_by varchar2(200 char),
    approved_via varchar2(16)
  )';
exception when others then
  if sqlcode != -1430 then raise; end if;
end;
-- statement
declare
begin
  execute immediate 'alter table sources add constraint sources_approved_prov_ck
    check (approved_version is null or provenance = ''derived'')';
exception when others then
  if sqlcode != -2264 then raise; end if;
end;
-- statement
declare
begin
  execute immediate 'alter table sources add constraint sources_approved_via_ck
    check (approved_via is null or approved_via in (''owner'', ''producer''))';
exception when others then
  if sqlcode != -2264 then raise; end if;
end;
-- statement
declare
begin
  execute immediate 'alter table sources add constraint sources_approved_tuple_ck
    check (
      (approved_version is null and approved_at is null and approved_by is null and approved_via is null)
      or (approved_version is not null and approved_at is not null and approved_by is not null and approved_via is not null)
    )';
exception when others then
  if sqlcode != -2264 then raise; end if;
end;
-- statement
create or replace trigger sources_approval_current
before insert or update on sources
for each row
begin
  if :new.provenance = 'derived'
     and :new.approved_version is not null
     and (:new.current_version is null or :new.approved_version <> :new.current_version) then
    :new.approved_version := null;
    :new.approved_at := null;
    :new.approved_by := null;
    :new.approved_via := null;
  end if;
end;
-- statement
declare
begin
  execute immediate 'create index sources_approved_idx
    on sources(provenance, approved_version, current_version)';
exception when others then
  if sqlcode not in (-955, -1408) then raise; end if;
end;
