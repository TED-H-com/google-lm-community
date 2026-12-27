# Local Oracle

`make dev-db` reuses the local `glm-oracle` container when it is already bound to
the requested loopback address and port. A container bound to another host or port
is refused and left unchanged. If absent, it
starts `container-registry.oracle.com/database/free:latest` with named volume
`glm-oracle-data` and a loopback port. New databases use `ENABLE_ARCHIVELOG=false`
and `ENABLE_FORCE_LOGGING=false` from creation. It never removes or recreates an
existing container. `GLM_ORACLE_CONTAINER` can select another local dev name
(`glm-oracle-N`, or `glm-oracle-test-up` for launcher testing).

Set `GLM_ORACLE_DATA_DIR` to bind database files at `/opt/oracle/oradata` instead
of using the named volume. The launcher creates the directory and uses a temporary
container to set ownership to the image's uid/gid 54321, without sudo. Nonempty
directories must contain this launcher's matching ownership marker and database;
unrelated contents are refused. Changing the location of an existing container is
refused; this option does not move an existing database.

If creation times out or exits, inspect `docker logs`: `ORA-12721` during
post-configuration, followed by `DATABASE SETUP WAS NOT SUCCESSFUL!` instead of
`DATABASE IS READY TO USE!`, indicates failed creation (even with one container).
Single mode deliberately retains the container and its files for inspection.
**`glm-oracle` may contain a development notebook: the following recovery deletes
that entire database. Use it only for a confirmed failed, disposable creation.**
Record the `/opt/oracle/oradata` mount before removing the container:

```sh
name="${GLM_ORACLE_CONTAINER:-glm-oracle}"
docker --host unix:///var/run/docker.sock logs --tail 100 "$name"
docker --host unix:///var/run/docker.sock inspect --format '{{range .Mounts}}{{if eq .Destination "/opt/oracle/oradata"}}{{.Type}} {{.Source}} {{.Name}}{{end}}{{end}}' "$name"
docker --host unix:///var/run/docker.sock rm -f "$name"
```

For a bind mount, set `GLM_ORACLE_DATA_DIR` to the exact inspected absolute path,
verify its `.glm-oracle-owner` names this container, then run
`sudo rm -rf -- "${GLM_ORACLE_DATA_DIR:?Set the inspected bind mount path first}"`
(the files belong to uid 54321). For the default named volume, instead run
`docker --host unix:///var/run/docker.sock volume rm "${name}-data"` after confirming
that volume name in the inspection output. Finally run `./dev/oracle-up.sh` again
with the same container, port and data-directory settings. Removing only the
container leaves the failed data behind and is insufficient.

After readiness, it checks the database log mode inside that container. An
ARCHIVELOG dev database is restarted in NOARCHIVELOG mode, then all pluggable
databases are reopened and their states saved. This prevents unbounded archived
redo accumulation and the resulting host I/O pressure. Existing archived logs
are not deleted. Disconnect dev clients before this one-time change; the helper
refuses to restart when other user sessions exist. An already-NOARCHIVELOG
database prints a no-op message and is not restarted.

The check uses the local Docker Unix socket and OS authentication inside the
official Oracle Free container; it never uses an application/admin DSN or a
remote Docker context. Autonomous Database is unaffected and stays in ARCHIVELOG.
For an additional local dev instance named `glm-oracle-N`, run
`./dev/oracle-noarchivelog.sh glm-oracle-N` explicitly after it is ready.

Put `GLM_ORACLE_PORT=15210` and `GLM_ORACLE_PASSWORD=...` in
`~/.config/google-lm/dev.env` (`chmod 600`). This file is a shell environment file;
quote values appropriately. This file is for the container helpers only: test and
live-browser launchers never read it or any other file under the real
`~/.config/google-lm/`. Export `GLM_TEST_ADMIN_DSN`, `GLM_TEST_ADMIN_USER`, and
`GLM_TEST_ADMIN_PASSWORD` explicitly before running them. Dev-db readiness always uses
the managed container's published loopback port, regardless of that DSN override.
The scripts also accept `ORACLE_PWD` as a password fallback. Default service:
`127.0.0.1:15210/FREEPDB1`; default test admin: `SYSTEM`.

The test suite creates random `GLMT_<24 uppercase hex characters>` schemas and drops them in fixture
cleanup, even on test failure. Each fixture keeps a live guard session until cleanup.
There is no startup sweep of other runs' schemas. Administrative privileges are used only to create/drop
test schemas and bootstrap application users. Runtime tests use application credentials.

`make test` calls `pytest-disktmp` when installed, otherwise creates and removes a
unique disk basetemp under `~/agent-work/tmp/pytest/`. Never use `/dev/shm` or tmpfs
for test data. `./dev/test.sh tests/test_store.py -x` runs a focused subset. Export
`GLM_ONNX_MODEL_PATH` to reuse an existing verified augmented model and avoid downloads;
otherwise `glm models fetch` populates the permitted immutable cache. The `onnx`
marker identifies model-dependent tests, and the full gate includes them.

Pytest isolates configuration before collection and again for each test. Registry,
model/channel profiles, cloud credentials, service environment, spool and caches
use disposable paths; optional backup paths are unset until a test supplies one.
An empty models file disables host API/CLI profile discovery. Tests can set their
own temporary files afterwards. Settings construction and service-environment
reads reject paths into the real private configuration directory; a session guard
compares names, sizes and modification times there without opening any files.
Each test also restores environment changes made by loading its fixture's service.env.
The browser launchers use the same isolation and metadata guard, inherited by
their API/worker and Playwright subprocesses. `make test`, `make check`, `make e2e`
and `make e2e-live` enter through these launchers.

### Storage latency

Every test creates, migrates and drops its schema. That lifecycle is bound by the
synchronous-write latency of the disk holding the database files. Measure a candidate
disk with `./dev/fsync-probe.py DIR`: it performs 300 4 KiB writes with `fdatasync`,
prints median/p90/max latency, and removes its temporary file.

On this machine the root disk (`nvme1n1`, LVM `/`) alternated between healthy and
collapsed states during four-worker runs: median 7 ms and p90 150–215 ms for 4 KiB
`fdatasync`. The `/data` disk (`nvme0n1`) measured 0.30 ms median and 0.45 ms p90,
and sustained about 1,850 flushes/s at 0.2 ms throughout a full suite. Empty-schema
tests cost 3–4 seconds on healthy storage and 13–17 seconds, with much longer
stalls, on the collapsing disk. A brief healthy probe does not exclude later stalls.
Choose a disk with sustained sub-millisecond `fdatasync` and set
`GLM_ORACLE_DATA_DIR` there. Never put database or pytest scratch on tmpfs.

### Disposable parallel pool

Create independent local databases with the same admin password as `oracle-up.sh`:

```sh
GLM_ORACLE_DATA_DIR=/data/google-lm/test-pool ./dev/oracle-pool.sh up 4
# Paste the two export lines printed when all databases are ready, then:
./dev/test.sh tests/test_store.py
./dev/oracle-pool.sh rm        # list owned containers/directories; no deletion
./dev/oracle-pool.sh rm --yes  # remove the listed disposable pool
```

The pool supports 1–10 instances named `glm-oracle-test-1` through `glm-oracle-test-N`.
It creates and waits for each missing instance in sequence, starts stopped instances,
and leaves ready ones running. Loopback ports begin at `GLM_ORACLE_POOL_PORT`
(default 15230). New databases disable archive and force logging. Files live under
`$GLM_ORACLE_DATA_DIR/test-N`, or in each disposable container's layer if unset.
Creation failure prints the last log lines and removes the failed new container and
its new data directory. Existing containers must carry the pool label and match the
requested port and storage location. Removal checks exact names, the pool label and
data ownership; it does not enumerate or prune unrelated Docker resources. The
parent data directory is retained. The scripts require Python 3.10+ and the local Docker
Unix socket, and ignore remote Docker contexts.

The launcher does not pre-size `USERS` or undo. A 30-test sample took 170.41 seconds
on a fresh instance and 153.67 seconds after growing both to 1 GB (`USERS` growth
128 MB). An unresized control improved from 161.09 to 141.64 seconds on repetition,
so the before/after gain did not establish a pre-sizing benefit.

Alternatively, export existing independent instances' comma-separated DSNs:

```sh
export GLM_TEST_ADMIN_DSNS='127.0.0.1:15211/FREEPDB1,127.0.0.1:15212/FREEPDB1,127.0.0.1:15213/FREEPDB1,127.0.0.1:15214/FREEPDB1'
export GLM_TEST_ADMIN_DSN='127.0.0.1:15211/FREEPDB1'
export GLM_PORT=18660
make test
```

With more than one DSN, `dev/test.sh` supplies pytest-xdist's `-n` (one worker per
instance) and `--dist=load` to distribute individual tests, including those in
large modules. Worker `gwN` uses DSN `N % number_of_DSNS`; its subprocesses inherit that
DSN. Parallel subprocess listeners use ephemeral loopback ports, including the
service/proxy helpers that use the `GLM_PORT` range in serial mode. Every test
still creates and drops its own schema and applies all migrations. The same tree (`21fb201`) and four workers took **82 min 14 s** on collapsing
root-disk storage and **21 min 59 s** on fast `/data` storage (1,020 passed,
4 skipped). The earlier finding favoring one worker per instance was measured on
the collapsing disk: its 100-test samples took 161 seconds with four-worker `load`,
243 seconds with eight-worker `load`, and 325 seconds with eight-worker `worksteal`.
Those numbers do not establish the best worker count on fast storage.

Full-suite measurements on the same four `/data` instances and tree, with `--dist=load`:

| Workers | Per instance | Wall | Result |
|---|---|---|---|
| 4 | 1 | 21 min 59 s | 1,020 passed, 4 skipped, 0 failed |
| 8 | 2 | 14 min 40 s | 1,016 passed, 4 skipped, 4 failed |

Two workers per instance was faster but not clean on Oracle Database Free, which
provides two CPU threads per instance: three archive tests failed with `SnapshotTooOld`
and one CLI timeout test failed. The snapshot failures are not explained by sharing an
instance: six instances with one worker each (17 min 26 s) also had three, on instances
that had already hosted a full run, while the first run on fresh instances had none.
These archive failures came from transient first-read ORA-01466 refusals at a valid SCN;
`w6-snap` fixes them with bounded retries at the same SCN.
Storage sustained about 1,850 flushes/s with four workers and 4,000–5,400 with eight,
at about 0.2 ms in both cases. **The default stays one worker per DSN. To go faster,
add instances rather than workers per instance.** The launcher does not size
Oracle workers from the host CPU count.

Worker scratch, spooling, CLI temporary directories and Hypothesis storage live
under the run's disk basetemp and are removed by the wrapper. Optional
`GLM_PAGES_RUN_DIR`, `GLM_CHANNEL_TRANSCRIPT`, and `GLM_ARCHIVE_TEST_SESSIONS`
outputs are retained under an additional `<run-id>/<worker-id>/` directory.
The verified ONNX model remains a shared immutable input. Pytest's result cache
is written by the controller only; the package manager manages its own locked cache.

Tests marked `oracle_exclusive` run with the other Oracle test workers idle. The
parallel collector places them last, and a shared/exclusive file lock under the
run's disk basetemp covers setup, the test, and teardown. The group covers
statement/timing measurements, skipped-update auditing, and the Studio
profile/content check that expects one job attempt. These cases exclude other
workers' DDL and checkpoint I/O while preserving their deadlines and assertions.
Unmarked tests retain concurrent execution. Serial mode adds neither locks nor reordering.

Caller arguments pass through unchanged: `./dev/test.sh tests/test_store.py -x`
works in either mode. For scheduling experiments, later `-n` and `--dist` options
override the defaults.
Worker restart is disabled so a crashed worker fails the run instead of being
silently reassigned and leaving fixture cleanup incomplete. Unset
`GLM_TEST_ADMIN_DSNS`, or give it one entry, to retain the original serial command
and `GLM_TEST_ADMIN_DSN` selection.

`make check` runs Ruff lint/format, Pyright, and all Oracle integration tests. It
installs dependencies through `uv` automatically. Tests do not manage containers.

Upload spooling uses `GLM_SPOOL_DIR` (default: the private `google-lm/spool` directory
under `XDG_CACHE_HOME` or `~/.cache`, mode 0700). Choose a disk-backed location when the
home/cache filesystem is tmpfs. Tests override it to their disk basetemp and verify
file cleanup on success, failure and cancellation.
