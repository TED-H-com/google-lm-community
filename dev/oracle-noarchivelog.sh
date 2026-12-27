#!/usr/bin/env bash
# Local Oracle Free development containers only; never connect through an application DSN.
set -euo pipefail
container="${1:-glm-oracle}"
if (( $# > 1 )) || [[ ! "$container" =~ ^glm-oracle(-[0-9]+|-test-([0-9]+|up))?$ ]]; then
  echo 'Expected a local dev container named glm-oracle, glm-oracle-N, or glm-oracle-test-N.' >&2
  exit 1
fi
# Ignore DOCKER_HOST/context overrides: this operation must stay on this machine.
docker=(docker --host unix:///var/run/docker.sock)
identity=$("${docker[@]}" inspect --format '{{.Config.Image}} {{.State.Running}}' "$container")
read -r image running <<< "$identity"
if [[ "$image" != container-registry.oracle.com/database/free:* &&
      "$image" != container-registry.oracle.com/database/free@* ]] || [[ "$running" != true ]]; then
  echo "$container must be a running official Oracle Free dev container." >&2
  exit 1
fi
sql() {
  "${docker[@]}" exec -i --user oracle "$container" \
    bash -c 'exec "$ORACLE_HOME/bin/sqlplus" -s / as sysdba'
}
mode=$(sql <<'SQL'
whenever oserror exit failure
whenever sqlerror exit failure
set heading off feedback off pagesize 0 verify off echo off
select log_mode from v$database;
exit
SQL
)
mode=$(tr -d '[:space:]' <<< "$mode")
case "$mode" in
  NOARCHIVELOG)
    echo "$container: already NOARCHIVELOG; no database restart or changes needed."
    exit 0
    ;;
  ARCHIVELOG) ;;
  *) echo "$container: unexpected log mode: $mode" >&2; exit 1 ;;
esac
# Startup must not interrupt another user's dev session. SQL*Plus's own session is excluded.
sql <<'SQL'
whenever oserror exit failure
whenever sqlerror exit failure
declare
  sessions integer;
begin
  select count(*) into sessions from v$session
  where type='USER' and sid <> to_number(sys_context('USERENV','SID'));
  if sessions <> 0 then
    raise_application_error(-20001, 'Dev database has active connections; disconnect them and rerun make dev-db');
  end if;
end;
/
exit
SQL
echo "$container: switching local dev database from ARCHIVELOG to NOARCHIVELOG to prevent archive accumulation."
echo "$container: restarting the database, then reopening and saving all pluggable database states."
sql <<'SQL'
whenever oserror exit failure
whenever sqlerror exit failure
shutdown immediate;
startup mount;
alter database noarchivelog;
alter database open;
alter pluggable database all open;
alter pluggable database all save state;
exit
SQL
echo "$container: NOARCHIVELOG configured. Existing archived logs were not deleted."
