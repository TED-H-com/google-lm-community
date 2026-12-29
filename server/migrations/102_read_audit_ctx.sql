-- Replace only the inline list check from 101. A retry can find either DDL already done.
declare
  installed number;
begin
  for r in (
    select constraint_name from user_constraints
    where table_name = 'READ_AUDIT' and constraint_type = 'C'
      and constraint_name <> 'READ_AUDIT_SURFACE_CK'
      and regexp_like(search_condition_vc, '^ *"?surface"? +in *\(', 'i')
  ) loop
    execute immediate 'alter table read_audit drop constraint ' || dbms_assert.enquote_name(r.constraint_name);
  end loop;
  select count(*) into installed from user_constraints
    where table_name = 'READ_AUDIT' and constraint_name = 'READ_AUDIT_SURFACE_CK';
  if installed = 0 then
    execute immediate q'[alter table read_audit add constraint read_audit_surface_ck
      check (surface in ('mcp_named','mcp_global','mcp_stdio','ctx'))]';
  end if;
end;
