# Backing Up, Restoring, and Moving a Notebook

Every google-lm notebook lives in its own Oracle AI Database schema. A **notebook archive** (`.glma`) packs that entire notebook—sources, raw files, extracted text, passages, embeddings, conversations, citations, notes, Joplin sync items, schedules, and audit history—into one streamed, checksummed file that can be verified without a database and restored into any prepared notebook database.

---

## 1. Back up tonight

### Single notebook from the command line

To avoid writing usable access tokens and channel secrets into an unencrypted file by accident, `glm archive export` asks you to choose one of `--encrypt`, `--without-credentials`, or `--plain-credentials` (calling `export` with none of the three exits with code `2`):

```sh
# Encrypted full backup (includes access tokens and channel credentials):
uv --directory server run glm archive export research \
  -o ~/backups/research.glma \
  --encrypt \
  --passphrase-file ~/.config/google-lm/secrets/archive_passphrase

# Unencrypted archive without credentials (still contains private content):
uv --directory server run glm archive export research \
  -o ~/backups/research-clean.glma \
  --without-credentials

# Unencrypted archive that keeps credentials in plaintext (only for private local storage):
uv --directory server run glm archive export research \
  -o ~/backups/research-plain.glma \
  --plain-credentials
```

Export refuses an existing destination by default. Pass `--overwrite` to replace it explicitly.

### Encrypted backup

Use `--encrypt` when storing archives on shared disks, NAS volumes, or cloud buckets. The passphrase is derived with Argon2id (64 MiB, 3 iterations, 4 lanes by default; bounded to 8 MiB–1 GiB memory, 1–10 iterations, 1–16 lanes) and the archive is encrypted with streamed ChaCha20-Poly1305.

Passphrases are **never** accepted as a command-line argument (which would expose them in `ps` and shell history). Supply one via a file, an environment variable, or an interactive terminal prompt (at least 8 Unicode characters after NFC normalization):

The first line of the file is read. If the file already exists, check that its mode is 0600. Keep a copy of the passphrase somewhere else safe; without it, no archive encrypted with it can be opened.

```sh
# Read passphrase from a 0600 file (recommended for timers and scripts)
install -m 0700 -d ~/.config/google-lm/secrets
# Create the file only if it is absent.
f=~/.config/google-lm/secrets/archive_passphrase
[ -e "$f" ] || [ -L "$f" ] || (
  umask 077
  set -C
  head -c 32 /dev/urandom | base64 > "$f"
)

uv --directory server run glm archive export research \
  -o ~/backups/research.glma \
  --encrypt \
  --passphrase-file ~/.config/google-lm/secrets/archive_passphrase
```

Or interactively on a terminal (prompts twice):

```sh
uv --directory server run glm archive export research -o ~/backups/research.glma --encrypt
```

### Nightly backup of every notebook

`glm archive backup` writes one `<slug>-<YYYYMMDDTHHMMSSZ>.glma` file per notebook under `--dir`. If that name is taken, it adds `-1`, `-2`, and so on before `.glma`. It writes to a unique `.partial` file (`.NAME.PID.RAND.partial`) first, verifies the archive before publishing it without overwriting an existing name, and deletes older archives beyond `--keep` **only after** the new archive has been verified:

```sh
uv --directory server run glm archive backup --all \
  --dir /var/backups/google-lm \
  --keep 14 \
  --encrypt \
  --passphrase-file ~/.config/google-lm/secrets/archive_passphrase
```

When run without a passphrase (and without `--plain-credentials`), `glm archive backup` never stops making backups: it leaves credentials out automatically, prints `(without credentials: no passphrase configured)` on every run, and sets `"without_credentials": true, "encrypted": false` in `--json` output so health checks can warn if encryption was omitted. If any notebook fails (for example, an Always Free database that is currently stopped), `backup` prints one clear line for the failed notebook, continues backing up the remaining notebooks, and exits with code `1`.

### From the web interface

Open the notebook, go to **Settings → Backup and move** (`設定 → 備份與搬移`), enter a passphrase (at least 8 characters) if you want an encrypted archive or want credentials included, and click **Download archive**. Credentials are included only when a passphrase is set. On browsers that support `showSaveFilePicker` (Chromium), the archive streams directly to disk; on browsers without a save-file picker (Firefox, Safari), downloads up to 512 MiB are saved in memory and larger archives show an error pointing to `glm archive export`.

When archive download, restore status, or restore events encounter unreadable notebook credential configuration, the API returns `503 notebook_configuration_unavailable`; variable names and file paths are written only to the server log.

---

## 2. Check and inspect an archive (no database needed)

Verify every record, table row count, table multiset SHA-256 checksum, and the whole-file digest without connecting to Oracle:

```sh
uv --directory server run glm archive verify ~/backups/research.glma
```

For an encrypted archive:

```sh
uv --directory server run glm archive verify ~/backups/research.glma \
  --passphrase-file ~/.config/google-lm/secrets/archive_passphrase
```

Inspect the manifest (source notebook title and ID, snapshot timestamp and SCN, migration history, embedding sets, and per-table row counts and byte sizes):

```sh
uv --directory server run glm archive show ~/backups/research.glma
uv --directory server run glm archive show ~/backups/research.glma --json
```

Exit codes for all `glm archive` commands:

| Exit code | Meaning |
| --- | --- |
| `0` | Success |
| `1` | Operational, database, or file-system error (`503 snapshot_too_old`, unreachable database, interrupted/failed restore, schema mismatch) |
| `2` | Usage error or passphrase too short (`--encrypt` with fewer than 8 characters, or `export` without `--encrypt`, `--without-credentials`, or `--plain-credentials`) |
| `3` | Archive file is damaged, truncated, not a `.glma` archive, exceeds size limits (`archive_too_large`), requires a passphrase, was given the wrong passphrase, or is an unencrypted archive given a passphrase (`archive_not_encrypted`) |
| `4` | Refused precondition (target not empty, target not prepared, confirmation mismatch, archive from a newer version, or restore already running/incomplete) |

Size and KDF safety bounds enforced while reading and restoring:

| Limit | Default | Environment variable |
| --- | --- | --- |
| Single uncompressed record | `16 MiB` | `GLM_ARCHIVE_MAX_RECORD_BYTES` |
| Single streamed LOB | `4 GiB` | `GLM_ARCHIVE_MAX_LOB_BYTES` |
| Total records per archive | `25,000,000` | `GLM_ARCHIVE_MAX_RECORDS` |
| Total inflated bytes | `25 GiB` | `GLM_ARCHIVE_MAX_INFLATED_BYTES` |
| HTTP upload file size | `20 GiB` | `GLM_ARCHIVE_MAX_UPLOAD_BYTES` |
| Spool directory total | `22 GiB` | `GLM_ARCHIVE_MAX_SPOOL_BYTES` |
| Argon2id KDF cost | `64 MiB`, `3` iterations, `4` lanes (accepted range: `8 MiB–1 GiB`, `1–10` iterations, `1–16` lanes) | `GLM_ARCHIVE_KDF_MEMORY_KIB`, `GLM_ARCHIVE_KDF_ITERATIONS`, `GLM_ARCHIVE_KDF_LANES` |

One archive verification runs at a time per process, and the target database's available quota is checked before setting the restore mark or dropping any object.
Restore copies its input to a private snapshot and verifies and loads that same snapshot. The snapshot counts against the spool limit alongside any uploaded or copied archive, so those operations need space for both files until restore ends.

---

## 3. Restore tomorrow

### Restore after a code rollback

[Code rollback](INSTALL.md#roll-back-the-code) repoints both `current` and `venv`
to the previous release and restarts the processes. It keeps the additive migrations.
The previous release can read, answer questions and ingest, but `glm doctor` reports
unknown versions (exit 1). Its importer and web restore refuse the newer journal
(`needs_migration`, CLI exit 4).

To replace the upgraded notebook, stop writers. Use the new release's executable
under `releases/` even while the links select the old release. It must know every
applied migration. If recovery removed that release, upgrade again first. Replace the
example path with the one printed by the upgrade. For your own encrypted backup run

```sh
new="$HOME/.local/share/google-lm/releases/release-NEW"
GLM_ARCHIVE_PASSPHRASE_FILE="$HOME/.config/google-lm/secrets/archive_passphrase" \
  "$new/bin/glm" archive import "$HOME/backups/research.glma" --into research \
  --replace --yes-replace research --with-credentials
```

Replacement discards changes since the backup. For a plain backup omit the passphrase
and `--with-credentials`, then reissue tokens and reconfigure other credentials.
Import applies the newer migrations after loading the backup. Restart the selected
release and verify the restored sources and citations. Use the same compatible executable
for any recovery commands below, including `db migrate` and `archive restore-clear`.

### Restore into a new empty notebook

By default, `glm archive import` and the web upload form **leave out credential material**, including access tokens, channel chat bindings, and pairing codes, even from older archives. The owner must pair chats again. For a **disaster restore of your own backup**, pass `--with-credentials` (or check **"This is my own backup: bring its access tokens and channel credentials"** in the web interface) to restore credentials that were included in the archive:

1. Prepare a fresh database schema (`glm db bootstrap` + `glm db init`, or `glm cloud create` for Autonomous AI Database). Before bootstrap, register the target, export the admin password in the shell running it, and provide the notebook password through the source named in its registry entry (export it too if the entry uses `password_env`):

   ```sh
   # Local Oracle Free container; the exported admin password is GLM_ORACLE_PASSWORD.
   uv --directory server run glm db bootstrap research_restored \
     --admin-user SYSTEM \
     --admin-password-env GLM_ORACLE_PASSWORD
   uv --directory server run glm db init research_restored --title "Placeholder"
   ```

2. Import the archive into the empty notebook (add `--with-credentials` for a disaster restore of your own backup):

   ```sh
   # Disaster restore of your own backup (brings access tokens and channel credentials):
   uv --directory server run glm archive import ~/backups/research.glma \
     --into research_restored \
     --with-credentials \
     --passphrase-file ~/.config/google-lm/secrets/archive_passphrase

   # Importing an archive from someone else (default: credentials left out):
   uv --directory server run glm archive import ~/shared/colleague.glma \
     --into research_restored
   ```

3. Or restore from the web interface: open the empty notebook, go to **Settings → Backup and move**, select the `.glma` file, enter the passphrase if encrypted, check **"This is my own backup: bring its access tokens and channel credentials"** if restoring your own backup, and click **Restore**. Progress streams live and the restore continues on the server even if you close the browser tab.

What `import` does:

- Verifies the entire archive and checks a conservative estimate for the rebuilt schema, rows, LOBs, and ordinary, text, and vector indexes against the target quota before touching the target database. The estimate may refuse a restore that would actually fit. Available space is the smaller of the configured database size and the user's default-tablespace quota (unlimited when `UNLIMITED TABLESPACE` is granted or the quota is unlimited), minus segments the restore does not drop. If that quota cannot be read, the restore is refused before anything is deleted.
- Checks that the target schema is prepared and empty, and that every table and column in the archive belongs to the target's archivable schema. User or job rows, including schedules and audit history, require replacement confirmation. Recorded initialization rows are ignored while unchanged; a worker heartbeat in its initialization row also leaves the notebook empty. For notebooks initialized before seed tracking, unknown rows require confirmation.
- Records a persistent restore mark (`ARCHIVE_RESTORE`) and sentinel journal checksum in a single transaction before dropping any object so that if the process is killed or the database stops for maintenance mid-restore, the notebook immediately stops reporting `ready`, refuses normal traffic (`409 restore_incomplete` to the owner), and `glm db check` / `glm archive status <slug>` reports the incomplete restore. Re-running `glm archive import` (or clicking **Restore again** in the web interface) starts over cleanly.
- If a restore stopped before any schema object was dropped (or after `glm db migrate` completed forward migrations), the owner can inspect and clear the leftover mark without re-importing:

  ```sh
  uv --directory server run glm archive restore-clear research_restored
  ```

- If the archive was created on an older schema version, loads the data at that version's shape and then runs all newer migrations forward so the restored notebook ends up identical to an in-place upgrade.
- Normalizes moment-in-time state: jobs that were `running` become `queued` (with their attempt counter decremented so they get a fresh run), worker leases (`locked_by`, `lease_until`) are cleared, messages interrupted mid-stream are marked `failed`, and an entry `notebook.restored` is appended to `audit_log`.
- Verifies every table's row count and SHA-256 multiset checksum against the manifest (accounting for redacted credentials when `--with-credentials` is off), and verifies that both the Oracle Text (`CONTAINS`) index and the vector (`VECTOR_DISTANCE`) index return passages.

### Replace an existing notebook in place

To overwrite a notebook that already has content, pass `--replace`. On a terminal, it asks you to type the target slug to confirm; in scripts, pass `--yes-replace <SLUG>`:

```sh
uv --directory server run glm archive import ~/backups/research.glma \
  --into research \
  --replace \
  --yes-replace research \
  --with-credentials \
  --passphrase-file ~/.config/google-lm/secrets/archive_passphrase
```

---

## 4. Move a notebook between local Oracle Free and Always Free Autonomous AI Database

### Local database → Autonomous AI Database

1. **Export from your local notebook:**

   ```sh
   uv --directory server run glm archive export research \
     -o ~/backups/research.glma \
     --encrypt \
     --passphrase-file ~/.config/google-lm/secrets/archive_passphrase
   ```

2. **Create and initialize the Autonomous AI Database notebook** (uploads the 384-dimension `multilingual_e5_small` ONNX model and registers the wallet in `~/.config/google-lm/databases.toml`):

   ```sh
   uv --directory server run glm cloud create research_cloud \
     --profile default \
     --title "Research"
   ```

   *(If you created the Autonomous Database manually in the OCI console instead of `glm cloud create`, download its wallet to `~/.config/google-lm/wallets/research_cloud/`, add `[databases.research_cloud]` to `~/.config/google-lm/databases.toml`, and follow the password prerequisites under “Restore into a new empty notebook” above, exporting `GLM_ADMIN_PASSWORD` as the admin password. Then run `glm db bootstrap research_cloud --admin-user ADMIN --admin-password-env GLM_ADMIN_PASSWORD` followed by `glm db init research_cloud --title "Research"`.)*

3. **Import the archive into the cloud notebook:**

   ```sh
   uv --directory server run glm archive import ~/backups/research.glma \
     --into research_cloud \
     --with-credentials \
     --passphrase-file ~/.config/google-lm/secrets/archive_passphrase
   ```

   - **When both notebooks use the same `oracle_onnx` embedding model:** `import` loads compatible passage vectors in batches (`executemany`). A complete set needs no rebuild. If the backup captured a rebuild in progress, check `reembedding` in the `--json` import result.
   - **When moving a local test notebook that used `fake` embeddings into an `oracle_onnx` cloud notebook:** `import` loads all sources, versions, passages, and chats immediately, and enqueues a `notebook.reembed` background job so the worker computes real ONNX vectors in batches.

4. **Switch your default slug (optional):** once `glm archive import` finishes and prints `"ok": true`, you can swap the `[databases.research]` entry in `~/.config/google-lm/databases.toml` to point at the cloud database.

### Autonomous AI Database → Local database

1. Make sure the cloud database is running (`uv --directory server run glm cloud start research_cloud` if stopped).
2. Copy directly into a local prepared notebook (pass `--with-credentials` to carry access tokens and channel credentials over):

   ```sh
   uv --directory server run glm archive copy research_cloud research_local --with-credentials
   ```

---

## 5. Copy a notebook or share it without credentials

### Duplicate a notebook between two registered databases

`glm archive copy` streams an archive from `SOURCE_SLUG` into a temporary spool file, restores it into `TARGET_SLUG`, and removes the temporary file when finished. By default credentials are left out; pass `--with-credentials` when moving your own notebook with its tokens:

```sh
# Copy content without credentials (default):
uv --directory server run glm archive copy research research_experiment

# Copy everything including access tokens and channel credentials:
uv --directory server run glm archive copy research research_clone --with-credentials
```

### Hand a notebook to someone else (`--without-credentials`)

**Check the content before sharing.** The notebook chosen for [research history](adr/0001-research-history.md) contains the owner’s conversations and quoted passages from other notebooks. A recipient who restores it as owner can read those copies, even if the original sources were deleted. Removing answers or conversations affects future exports only. Earlier archives keep their copies.

If the recipient may read everything in the archive, use `--without-credentials` to exclude credentials. In the web UI, download without a passphrase or check **Leave out access tokens and other credentials**.

```sh
uv --directory server run glm archive export research \
  -o ~/shared/research-clean.glma \
  --without-credentials

# Or database-to-database:
uv --directory server run glm archive copy research shared_copy --without-credentials
```

`--without-credentials` omits access tokens, all channel bindings and pairing codes (including used codes), rows that reference those tables, and every job whose kind starts with `channel.`. This also leaves out the channel inbox and delivery history associated with the bindings. A row that stays does not name a job that was left out: a nullable foreign key to `jobs` is written null when it names a `channel.*` job. A restore without credentials clears that column and then deletes those jobs, even when an older archive still contains them. Credential-marked columns are written as `NULL`, while sources, passages, embeddings, conversations, citations, notes, and Joplin content remain intact.


## Restore maintenance and current portability limits

Run the current code and migration 091 in every writer process before restoring. The importer
verifies the archive, drains active database transactions, then closes a database write fence
before dropping objects. Work admitted before that mark cannot write into the restored notebook,
including work that released its session for a model call. API requests and worker polls start
fresh operations automatically. Restart standalone channel pollers after restoration to begin
fresh intake. An intact failed mark can be cleared with `glm archive restore-clear <slug>`; after
any drop, retry the same file, or import your verified pre-restore backup to go back.

If a killed restore reached `migrating`, wait for its heartbeat lease to expire (60 seconds
by default), run `glm db migrate <slug>`, then `glm archive restore-clear <slug>`. For a step
that touches `archive_fence`, the migration session checks exclusive access, restore
ownership and lease expiry before executing the step and again before recording it.
A failed check rolls back the DML. Oracle commits DDL implicitly, so a failed second
check cannot undo it. A fresh restore lease prevents recovery.

Restore uses two pooled sessions (`GLM_POOL_MAX >= 2` for the API,
`GLM_CLIENT_POOL_MAX >= 2` for the CLI), with the heartbeat separate from LOB writes.
Failure recording uses a fresh session if either was interrupted, and reports any inability to
record failure.

Restore supersedes queued or running `notebook.reembed` jobs from the archive. It queues
one new job for the destination model if the models or embedding parameters differ, the
built-in ONNX digest is missing or different, or any current passage in a nondeleted
source lacks a vector in the active set. In the JSON result, `reembedding.job_id` identifies the job.
When no rebuild is needed, `reembedding` is `null`. Keyword search remains available during the rebuild.

Historical text stays unchanged. Import records the notebook's original slug/public URL, so
notes resolve their own passage and attachment links in the current notebook when displayed,
edited, exported to Joplin or synced. Other notebook/host links remain unchanged. This works
through a copy of a copy; older archives without a public URL can prove relative links only.

Metadata records are capped at 1 MiB, JSON cells at 1,048,576 code points, nesting at 64,
and tables/columns at 1024 each. Other limits remain in the table above. Upload/copy temporary
files go under `GLM_SPOOL_DIR`; exports use a unique partial beside the destination. Disk-full
errors fail the operation and remove its partial; a crash leaves a PID-tagged file cleaned on the
next archive sweep after the owner exits. Live-PID files are preserved, including same-process work.
The spool limit is enforced while writing across cooperating processes. File export paths remain
bounded by the destination filesystem's capacity.


## Scheduled backups and restore drill

`glm service install --backup-dir DIR --backup-keep 7` writes a persistent nightly timer
running `glm archive backup --all --dir DIR --keep 7 --json`. Any failed notebook makes the
unit fail (exit 1), names that notebook, and does not prevent the remaining backups.
Files are `SLUG-YYYYMMDDTHHMMSSZ.glma`, with an optional numeric collision suffix before `.glma`; partial files never count as completed backups.
Set `GLM_ARCHIVE_PASSPHRASE_FILE` in `service.env` to a mode-0600 file in the secrets
directory. Only its first line is read. Keep a copy off-host. The backup unit removes
`GLM_ARCHIVE_PASSPHRASE` from its environment and ignores that variable in `service.env`;
passphrase values must never go in a unit or command line. With no file configured,
backups are unencrypted and omit credential columns; issue new tokens and configure
channel/feed secrets after restoring.

Doctor reports each notebook's newest filename, UTC filename age, encryption and credential
policy, and full-file/record checksum verification. Each verifier has the doctor check deadline
(default 3 seconds) and is killed and joined on expiry. An incomplete check is a warning,
not proof of corruption. Missing passphrases leave credential contents unknown; a damaged
archive is a failure. A notebook with no backup yet is a warning state. This checks integrity,
not restoration or off-host durability. For a large archive run `glm archive verify FILE`
separately. Doctor exit codes remain 0 for healthy/warnings, 1 for failures, 2 for bad usage.

Before a release and periodically thereafter, run this drill using a separately prepared,
empty notebook registered as `drill` (bootstrap and init as in the install guide):

```sh
glm archive backup production --dir BACKUPS --keep 7 --json
glm archive verify BACKUPS/production-YYYYMMDDTHHMMSSZ.glma
glm archive show BACKUPS/production-YYYYMMDDTHHMMSSZ.glma --json
glm archive import BACKUPS/production-YYYYMMDDTHHMMSSZ.glma --into drill
```

Supply `--passphrase-file FILE` to verify/show/import for an encrypted archive, and
`--with-credentials` only when you intend to restore credentials. Import compares every
table's counts/checksums and checks keyword/vector retrieval; inspect its verification result,
compare a known source's text and citations, then ask a known question in the restored notebook.
The automated drill is `tests/ops/test_backups.py` (deterministic model, real Oracle).
In a renamed drill, check historical passage and attachment links in Notes and Joplin exports.
They should resolve in the restored notebook while the stored Markdown remains unchanged.
All writer processes must use the current code and migration 091 for the database fence.
Never replace the production notebook just to test a backup.
