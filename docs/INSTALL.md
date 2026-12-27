# Installing and Operating `google-lm`

[Quickstart](../README.en.md) · [本機快速開始](../README.md)

This guide covers installing `google-lm` on a Linux host, connecting an Oracle AI Database (Always Free Autonomous AI Database or local Oracle AI Database Free), configuring chat models, running as a `systemd` service with nightly `.glma` backups, placing an HTTPS reverse proxy in front, upgrading without data loss, and diagnosing problems with `glm doctor`.

For Traditional Chinese (Taiwan), see [`docs/INSTALL.zh-TW.md`](./INSTALL.zh-TW.md).

---

## 1. First-Run Setup

Choose one database path before starting. For Autonomous Always Free, check the [OCI account and CLI prerequisites](CLOUD.md). For local Oracle Free, have Docker ready. For a first cited answer, follow [Model Setup](#3-model-setup) before running a live model check. The installer prepares the release and configuration templates; it does not provision a notebook or start the service.

```bash
# 1. Package installed: clone and run the installer (checks uv, Node >= 24, libseccomp, pnpm, git; builds web UI; installs ~/.local/bin/glm)
git clone https://github.com/TED-H-com/google-lm-community.git google-lm
cd google-lm
GLM_UV_SYNC_ARGS='--extra cloud' ./deploy/install.sh
export PATH="$HOME/.local/bin:$PATH"

# 2. Notebook and model ready: choose 2A or 2B, then configure your chat model.
# 2A. Option A — Oracle Autonomous AI Database Always Free (recommended for cloud persistence)
glm cloud create research --profile DEFAULT --title "Research Workspace"

# 2B. Option B — Local Oracle AI Database Free container (for local / development hosts)
export GLM_ORACLE_PORT=15210
export GLM_ORACLE_PASSWORD="<container-system-password>"
export GLM_DB_RESEARCH_PASSWORD="<choose-app-password>"
printf 'GLM_ORACLE_PORT=%s\nGLM_ORACLE_PASSWORD="%s"\n' "$GLM_ORACLE_PORT" "$GLM_ORACLE_PASSWORD" > "$HOME/.config/google-lm/dev.env"
chmod 600 "$HOME/.config/google-lm/dev.env"
make dev-db
cat >> "$HOME/.config/google-lm/databases.toml" <<TOML
[databases.research]
dsn = "127.0.0.1:${GLM_ORACLE_PORT}/FREEPDB1"
user = "GLM_RESEARCH"
password_env = "GLM_DB_RESEARCH_PASSWORD"
quota_gb = 20
TOML
printf 'GLM_DB_RESEARCH_PASSWORD="%s"\n' "$GLM_DB_RESEARCH_PASSWORD" >> "$HOME/.config/google-lm/service.env"
glm db bootstrap research --admin-user SYSTEM --admin-password-env GLM_ORACLE_PASSWORD
glm db init research --title "Research Workspace"

# 3. Install and start the systemd user service with nightly backups (or run `glm up` in the foreground)
glm service install --backup-dir "$HOME/.local/share/google-lm/backups" --backup-keep 7

# 4. Check the installed release, database, worker and API.
glm doctor
# After configuring a chat profile, add --models when live model calls are approved.

# 5. Open the workspace in your browser
# Read your owner token from ~/.config/google-lm/service.env (GLM_OWNER_TOKEN) and open http://127.0.0.1:8000
```

Follow the [sample question](../README.en.md) after setup and check the citation against the original passage.

The quickstart includes the optional OCI SDK in the installed release. For local-only use, omit
`GLM_UV_SYNC_ARGS='--extra cloud'`. Running `uv sync --extra cloud` in `server/` alone does not add
the SDK to the separately installed `~/.local/bin/glm` release.

The installer writes an independent random `GLM_SESSION_SECRET` to a new private
`service.env`. Both `glm service install` and `glm service refresh` remove duplicate
assignments and keep the last value if it is nonempty. If the key is missing or the last
value is empty, they use the process environment or generate a key. Upgrades
also update older files without managed units. If a new key was generated, sign in again
after the restart.
Subsequent restarts and separate API processes share the saved key. Changing the key or
the owner token invalidates sessions. Without a configured key each process uses its
own temporary key. `glm doctor` reports the setting in its own environment.

To verify prerequisites without writing any files:

```bash
./deploy/install.sh --check
```

Page answers are rendered on the server. Install Node 24 LTS or newer and put its `bin` directory on the service's `PATH`. Install `libseccomp2` on Debian/Ubuntu (`sudo apt install libseccomp2`) or `libseccomp` on Fedora (`sudo dnf install libseccomp`). `glm doctor` runs the same isolated renderer probe as the page status API.

---

## 2. Database Options

Every notebook lives in its own self-contained Oracle schema (`One notebook = one database`). You can use either database option—or mix both in `~/.config/google-lm/databases.toml` and move notebooks between them with `glm archive`.

| Option | Best for | Capacity & Limits | Setup Guide |
| :--- | :--- | :--- | :--- |
| **Oracle Cloud Always Free Autonomous AI Database (26ai)** | Permanent personal or team research workspace with zero host disk usage and managed mTLS security | 2 Always Free databases per OCI tenancy, 20 GB storage per database, up to 30 concurrent sessions | [`docs/CLOUD.md`](./CLOUD.md) (`glm cloud create <slug> --profile <profile> --title "<title>"`) |
| **Local Oracle AI Database Free Container (`dev/oracle-up.sh`)** | Offline workstations, local testing, or hosts with >= 4 GB RAM and Docker | Up to 12 GB user data per pluggable database (`FREEPDB1`), local TCP connection | `make dev-db` + `glm db bootstrap <slug> --admin-user SYSTEM --admin-password-env GLM_ORACLE_PASSWORD` + `glm db init <slug> --title "<title>"` |

### Example `~/.config/google-lm/databases.toml` (`0600`)

A malformed or partially written `databases.toml` can prevent `glm serve` from starting.
Write updates to a complete temporary file and replace the registry atomically; if startup fails,
repair the TOML and its required fields before restarting.

```toml
# Cloud notebook (mTLS PEM wallet downloaded by `glm cloud create`)
[databases.urban]
dsn = "urban_tp"
user = "GLM_URBAN"
password_env = "GLM_DB_URBAN_PASSWORD"
wallet_dir = "~/.config/google-lm/wallets/urban"
wallet_password_env = "GLM_DB_URBAN_WALLET_PASSWORD"
quota_gb = 20

# Local Oracle Free container notebook
[databases.local_notes]
dsn = "127.0.0.1:15210/FREEPDB1"
user = "GLM_LOCAL_NOTES"
password_env = "GLM_DB_LOCAL_NOTES_PASSWORD"
quota_gb = 20
```

Put the referenced password variables (`GLM_DB_URBAN_PASSWORD`, etc.) in `~/.config/google-lm/service.env` (`0600`). Pools start at zero; API and worker processes use `GLM_POOL_MAX` (default `4`), and other processes use `GLM_CLIENT_POOL_MAX` (default `2`), both with a maximum of `10`. Count all processes against the 30-session Always Free database limit.

Entries with the same DSN and database user share a pool. When connection settings or a password file change, the old pool stops lending; replacement sessions wait until it has closed. `GLM_POOL_RETIRE_GRACE_SECONDS` defaults to 30 seconds and controls how long borrowed sessions can finish before they are interrupted. Until a newly reached database's notebook ID is known, its session may wait for room in other full pools; idle sessions can be closed to make room. Administrative bootstrap sessions also use this limit and may wait for other sessions to close. The notebook list marks a later entry as `duplicate_of` when different connections resolve to the same notebook ID; `glm doctor` reports the duplicate. When the database refuses a login for its credentials (such as `ORA-01017` or a locked account `ORA-28000`), the registry remembers the refusal in memory and tries that entry again only after fifteen minutes or after its configuration or credential value has changed, so repeated probes and requests do not slow down or lock the database account.

---

## 3. Model Setup

`google-lm` supports two model families. By default, `./deploy/install.sh` writes `~/.config/google-lm/models.toml.example` and leaves `models.toml` absent so automatic discovery is enabled:

1. **CLI subscription runners (`provider = "cli"`)**: uses your existing local login to `claude` (Claude Code), `codex` (OpenAI Codex CLI), `agy` (Antigravity CLI), or `grok`. When `models.toml` is absent, `google-lm` automatically detects signed-in CLI runners on `PATH`.
2. **API-key providers (`provider = "anthropic"` or `provider = "openai_compat"`)**: connects directly to Anthropic, OpenAI, Google Gemini, xAI, OpenRouter, or a local Ollama / vLLM server using an environment variable name in `api_key_env` (never paste a raw secret key into `models.toml`). Copy `models.toml.example` to `models.toml` (`chmod 600 ~/.config/google-lm/models.toml`) when pinning explicit profiles.

```toml
[profiles.claude]
provider = "cli"
runner = "claude"
model = "claude-opus-5-5"
effort = "low"

[profiles.openai]
provider = "openai_compat"
model = "gpt-6.1"
base_url = "https://api.openai.com/v1"
api_key_env = "OPENAI_API_KEY"

[profiles.local_ollama]
provider = "openai_compat"
model = "qwen3:8b"
base_url = "http://127.0.0.1:11434/v1"

[defaults]
chat = "claude"
fast = "claude"
```

### Set the chat input limit

A profile can set `max_input_tokens`. The fixed chat instructions alone cost about **1114** tokens by the [writer's estimate](api/answers.md). The minimum accepted setting of 1024 therefore blocks every cited answer. Allow extra room for the question, conversation history, passages and any CLI formatting. `glm doctor` warns when a profile's limit falls below the instruction cost.

### Keep the chat models local

The chat picker changes only the model that writes the answer. A separate **Fast model** may handle search planning and conversation titles. A remote Fast model can receive the question, recent turns for planning, or an excerpt of the answer for a title, even when the writer is local.

To keep these chat model calls local, use a `models.toml` with only local endpoints and set both defaults to local profiles. For the local profile above, replace its defaults with:

```toml
[defaults]
chat = "local_ollama"
fast = "local_ollama"
```

In each notebook, including existing ones, check **Settings → Default models**: set both **Conversation model** and **Fast model** to local profiles. A notebook's saved choices take precedence over the global defaults. Keep the answer picker on a local profile too. This covers chat model calls, not the network or model settings of other features.

### Note on Running CLI Models Under `systemd`

CLI subscription tools (`claude`, `codex`, `agy`, `grok`) read their credentials from `$HOME` (for example `~/.claude/`, `~/.codex/`, `~/.config/`) and live in user binary directories (`~/.local/bin`, `~/.npm-global/bin`, `/usr/local/bin`). `glm service install` preserves `$HOME` and `PATH` in the rendered unit and sets `ProtectHome=no` so CLI runners can refresh OAuth tokens inside the service sandbox.

Verify that configured or discovered models respond with a live probe:

```bash
glm doctor --models
```

---

## 4. Running as a Service (`glm up` and `glm service`)

### Foreground Supervisor (`glm up`)

`glm up` runs the FastAPI HTTP server (`glm serve`) and background job worker (`glm worker`) together in one supervised process tree:
- Restarts either child with exponential backoff (`1s` → `2s` → `4s` → … → `30s`, resetting after `60s` of healthy uptime) if it exits unexpectedly, and exits non-zero after 5 rapid failures.
- Forwards `SIGINT`/`SIGTERM` to both process groups and waits up to `GLM_SHUTDOWN_GRACE_SECONDS` (20s default) for in-flight answers and active jobs to finish cleanly.

### `systemd` Service Management (`glm service`)

```bash
# Preview units and proposed environment values (secrets redacted; no writes)
glm service install --print --backup-dir "$HOME/.local/share/google-lm/backups"

# Install and start as a user service (~/.config/systemd/user/google-lm.service)
glm service install \
  --host 127.0.0.1 \
  --port 8000 \
  --public-url https://notebooks.example.com \
  --backup-dir "$HOME/.local/share/google-lm/backups" \
  --backup-keep 7

# Enable lingering so the user service starts at boot without an interactive login session
sudo loginctl enable-linger "$USER"
```

`glm` reads `service.env` from `GLM_CONFIG_DIR` itself on startup (the unit files set `GLM_CONFIG_DIR` and do not use `EnvironmentFile=`). Existing `service.env` keys are preserved, even when install flags specify different values. The preview
shows the effective merged environment with secrets redacted; both preview and installation name each
flag overridden by an existing value. Edit that private file to change the intended host/port/public URL.
Backup unit command-line options retain their existing precedence and are shown in the rendered unit.
`glm up` accepts no host/port flags: use `GLM_HOST`/`GLM_PORT` in
`service.env` or the process environment. Never source `service.env` as a shell script.

If you prefer a system-wide unit in `/etc/systemd/system/google-lm.service` (running as your invoking non-root user account via `SUDO_USER`, never `root`), pass `--system`:

```bash
sudo env PATH="$PATH" glm service install --system --backup-dir /var/backups/google-lm
```

Note: `--system` unit rendering and path ownership resolution are verified with `systemd-analyze verify`; end-to-end live unit execution in the test suite runs in `--user` mode.

If you prefer separate `google-lm-api.service` and `google-lm-worker.service` units instead of `glm up`, add `--split` (to switch an existing installation between single and `--split` shapes, run `glm service uninstall` first).

Day-to-day service commands:

```bash
glm service status          # systemctl status for owned units
glm service logs -f         # follow journalctl logs for service and backup units
glm service refresh         # re-render owned unit files in place and daemon-reload if changed
glm service restart         # restart the running service
glm service stop            # stop the running service
glm service uninstall       # disable and remove unit files (retains ~/.config/google-lm, wallets, backups, and DBs)
```

`glm service refresh` re-renders the owned unit files in place (preserving single vs `--split` shape and any backup timer configured in `service.env`), rewrites only files whose contents changed, and runs `daemon-reload` when needed without restarting services. It ensures an existing `service.env` has one nonempty `GLM_SESSION_SECRET`, preserving unrelated lines and refusing symlinks. It locks the update and replaces the file atomically with mode `0600`. If your journal from an earlier installation showed `EnvironmentFile= path is not absolute, ignoring: "/…/service.env"`, that warning was harmless because `glm` read `service.env` itself, and it is gone after `glm service refresh` (or `glm service upgrade`).

The first install and `glm service refresh --reset-path` put the service user's
`~/.local/bin` and `~/.npm-global/bin` before the caller's `PATH`. They keep the first
occurrence of each exact directory. Use absolute, nonempty entries. An unset `PATH`
defaults to `/usr/local/bin:/usr/bin:/bin`. An empty value, a trailing colon, `.` or a
literal `~/bin` stops the operation before any unit is written.

Doctor, reinstall and ordinary refresh (including upgrades) use the complete installed
`PATH` for all managed services, including backups. The timer has none. Repeated directories
in a valid installed path stay in place. Doctor cannot detect a consistent edit to every
installed path. Refresh can repair a missing line or unit from a sibling when it can
identify the layout. If no path survives, the two home directories precede the default above.

Conflicting, duplicate or malformed PATH assignments require explicit repair. Check the
shell's tool locations and trust every directory before rebuilding the path. For a user
service run `glm service refresh --reset-path`. For a system service, sudo may substitute
its own `secure_path`. To pass the reviewed shell path through, run
`sudo env PATH="$PATH" glm service refresh --system --reset-path` as the service account.
Repeat `--name NAME` if applicable. Restart the service to apply the change.

When upgrading from an older release, use this checkout's `deploy/upgrade.sh` to
check the installed PATH before stopping backups or migrating. The script refuses
unsafe or ambiguous assignments and leaves the current release selected. If the
installed CLI lacks `--reset-path`, back up the managed units and explicitly correct
the `Environment="PATH=…"` line in each service. Keep the intended directory order,
use the same verified absolute paths everywhere, and leave the timer alone. Run
`systemctl --user daemon-reload` (or `sudo systemctl daemon-reload` for system units)
and retry. Older upgrade scripts may reach migration before refresh rejects a bad
path. Automatic code rollback leaves applied additive migrations in place.

When `--backup-dir DIR` is provided, `glm service install` also enables `google-lm-backup.timer` (`OnCalendar=*-*-* 03:30:00`, `RandomizedDelaySec=15m`, `Persistent=yes`), which runs `glm archive backup --all --dir DIR --keep N` nightly and prunes older `<slug>-<UTC timestamp>.glma` archives. By default, when no passphrase file is configured, `glm archive backup` writes unencrypted `.glma` archives **without credentials** (after restoring, you will have to issue tokens again and re-enter channel and feed secrets). To include encrypted credential material in backups, create a mode-`0600` passphrase file, set `GLM_ARCHIVE_PASSPHRASE_FILE` to its path in `~/.config/google-lm/service.env`, and keep a copy of that passphrase somewhere other than this machine—an encrypted backup cannot be read without it. The installer never invents a passphrase automatically.

---

## 5. Putting HTTPS in Front (`deploy/proxy/`)

`google-lm` binds `127.0.0.1:8000` by default. Configurations for **Caddy**, **nginx**, and **Cloudflare Tunnel** live in [`deploy/proxy/`](../deploy/proxy/README.md):

- **Caddy** ([`deploy/proxy/Caddyfile`](../deploy/proxy/Caddyfile)): automatic HTTPS, `flush_interval -1` for unbuffered SSE streams, `request_body { max_size 100MB }`, `600s` read/write timeouts for long CLI-model answers, and full WebDAV method pass-through on `/dav/<notebook>`.
- **nginx** ([`deploy/proxy/nginx.conf`](../deploy/proxy/nginx.conf)): TLS 1.2/1.3, `proxy_http_version 1.1`, `proxy_buffering off`, `proxy_request_buffering off`, `chunked_transfer_encoding on`, `proxy_read_timeout 600s`, and `client_max_body_size 100m`.
- **Cloudflare Tunnel** ([`deploy/proxy/cloudflared.yml`](../deploy/proxy/cloudflared.yml)): `http://127.0.0.1:8000` origin with `connectTimeout: 30s` and `noHappyEyeballs: true`. See [`deploy/proxy/README.md`](../deploy/proxy/README.md) for the Cloudflare dashboard cache and WAF rules required for SSE streaming and Joplin WebDAV.

When you run `glm service install --public-url https://notebooks.example.com`, it automatically sets `GLM_TRUSTED_PROXIES="127.0.0.1"` in `~/.config/google-lm/service.env` if `GLM_TRUSTED_PROXIES` is not already set, and prints a notice that it did so:

```ini
GLM_PUBLIC_URL="https://notebooks.example.com"
GLM_TRUSTED_PROXIES="127.0.0.1"
```

- `GLM_PUBLIC_URL` sets the external base URL shown in Settings → **Connect** for MCP clients (Claude Code, Claude Desktop, Cursor, Codex), OpenAI-compatible clients, and Joplin WebDAV sync (`docs/CONNECT.md`).
- `GLM_TRUSTED_PROXIES` restricts which peers may supply `X-Forwarded-For`, `X-Forwarded-Proto`, and `X-Forwarded-Host`. Browser cookie sessions require `X-Forwarded-Proto: https` from a trusted proxy so `Origin` CSRF validation matches the `https://` public URL. If your reverse proxy runs on another machine or inside a container bridge network rather than `127.0.0.1`, replace `127.0.0.1` in `GLM_TRUSTED_PROXIES` with that proxy host's IP address or CIDR block.

---

## 6. Upgrading, Backup & Restore, and Moving to a New Machine

### Upgrading (`deploy/upgrade.sh`)

```bash
./deploy/upgrade.sh
# Or via the CLI (optionally passing a Git ref or --no-fetch):
glm service upgrade
```

Repeat the `--name` option if you chose a service name. For system units, run
`sudo env PATH="$PATH" ./deploy/upgrade.sh --system` with the same name.

The upgrade checks the systemd state of every unit it manages before stopping anything or migrating. If the user bus is unavailable, run the command in a login session of the service user or set `XDG_RUNTIME_DIR` to that user's runtime directory. Units that are starting, reloading or stopping count as running.

The upgrade script proceeds in four steps.

1. Resolves the target Git revision and stages a fresh virtualenv and production `web_dist` bundle under `~/.local/share/google-lm/releases/` while the service is still running.
2. Suspends active owned backup units and runs `glm db migrate --all` while the old API and worker keep running. Additive migrations preserve compatibility with the old release. Unreachable notebooks are named and skipped; finish with `glm db migrate <slug>` when they return. A reachable migration failure leaves the old release selected and restores backup units.
3. Stops the active API and worker units, switches the `current` and `venv` links atomically one at a time, runs `glm service refresh` and restarts those units. A combined service or API unit must pass `/api/v1/health`. The script waits up to 90 seconds by default for each API start, including recovery of the previous release. Set `GLM_UPGRADE_HEALTH_SECONDS` to a whole number from 1 to 900 to change this limit. A separate worker must remain active and running with the same systemd `InvocationID` through two more checks one second apart. A worker-only restart skips HTTP. This checks process liveness only. If activation fails, the script restores both links and the exact previous unit files, runs `daemon-reload` and attempts to restart the old units with the same checks. It reports any recovery failure.
4. Restores previously active backup units, removes staged trees and older releases, retains the current and previous releases and runs `glm doctor`. Diagnostic failures print an attention heading and leave a successful upgrade in place.

For an upgrade, exit code **0** means installation and all applicable restart checks succeeded, even if `glm doctor` reported a failure. **1** indicates an upgrade or recovery failure, including an unreadable unit state. **2** indicates an invalid argument, revision or `GLM_UPGRADE_HEALTH_SECONDS` value. **75** means another upgrade holds the installation lock. Retry after it finishes. A failed Git fetch or a lock error other than contention can return the underlying command's exit code.

If no managed service was active, the links now select the new build. Restart any API,
worker or other process started by hand before checking the running version.

#### Roll back the code

Use the previous release directory printed by the upgrade. For example, with the
default installation root and service name, replace the example release name below.

```bash
root="$HOME/.local/share/google-lm"
old="$root/releases/release-OLD"
ln -sfn "$old" "$root/current" && ln -sfn "$old" "$root/venv"
"$root/current/bin/glm" service restart
```

For managed units, use the restart command printed by the upgrade. It includes the
installed `--name` and uses `sudo` with `--system` for system units. Restart manual
processes yourself. The database keeps its newer additive migrations. The previous
release can read sources, answer questions and ingest new material. Its `doctor`
reports unknown migrations (exit 1). Archive import and web restore refuse this newer
journal (`needs_migration`, CLI exit 4). Leave the journal intact.

**To replace data after rollback**, stop writers and run the importer that knows every
applied migration. Use the new release's absolute path under `releases/` printed by the
upgrade, even while both links select the old code. If automatic recovery removed it,
upgrade again first. See [the replacement command](BACKUP.md#restore-after-a-code-rollback).
The ordinary `glm` examples below assume the selected release knows the target schema.

Check the active build identity at any time:

```bash
glm version --json
curl -s http://127.0.0.1:8000/api/v1/health
```

### Backup, Restore, and Moving Between Local and Cloud

Doctor verifies archives within a bounded deadline; see [backup checks and restore drill](BACKUP.md#scheduled-backups-and-restore-drill).

```bash
# Back up all notebooks (or one notebook) to portable self-contained .glma archives
glm archive backup --all --dir "$HOME/.local/share/google-lm/backups" --keep 7
glm archive verify "$HOME/.local/share/google-lm/backups/urban-20261110T033000Z.glma"

# Restore into a prepared empty notebook database (for example, after creating a new cloud notebook)
glm cloud create urban_cloud --profile DEFAULT --title "Urban Research"
glm archive import "$HOME/.local/share/google-lm/backups/urban-20261110T033000Z.glma" --into urban_cloud --with-credentials

# Restore over an existing damaged notebook database
glm archive import "$HOME/.local/share/google-lm/backups/urban-20261110T033000Z.glma" --into urban --replace --yes-replace urban --with-credentials
```

When `GLM_ARCHIVE_PASSPHRASE_FILE` is not set, `glm archive backup` writes unencrypted archives without credentials (tokens must be re-issued and channel/feed secrets re-entered after import). To include credentials, point `GLM_ARCHIVE_PASSPHRASE_FILE` at a mode-`0600` passphrase file, store a copy of the passphrase off-host (encrypted backups cannot be opened without it), and pass `--with-credentials` to `glm archive import`.

To move an entire installation to a new Linux host:
1. Copy `~/.config/google-lm/` (including `databases.toml`, `models.toml` if used, `service.env`, and `wallets/`) to the new host with `0700` directory and `0600` file permissions.
2. Clone the repository on the new host and run `./deploy/install.sh`.
3. Run `glm service install` and `glm doctor`. Because all notebook state (sources, blobs, chunks, vectors, chats, notes, tokens, jobs, and audit logs) lives inside Oracle AI Database, nothing else needs to be copied.

---

## 7. Troubleshooting with `glm doctor`

Run `glm doctor` (or `glm doctor --json`, or visit **Settings → System** in the web UI) whenever setting up or diagnosing an installation. Exit code `0` means all checks are `ok` or `warning`; exit code `1` means at least one check is `failure`.

| Check ID | Scope | What It Verifies | How to Fix `warning` / `failure` |
| :--- | :--- | :--- | :--- |
| `service.page_renderer` | Host | The isolated page renderer starts using the same probe as pages/status | Install Node 24 or newer and libseccomp2 (Debian/Ubuntu) or libseccomp (Fedora); rebuild with make web |
| `config.directory` | Host | `~/.config/google-lm` exists, is owned by the current user, and is mode `0700` | Run `chmod 700 ~/.config/google-lm` |
| `config.databases` | Host | `databases.toml` exists, is owned by the current user, and is mode `0600` | Create `~/.config/google-lm/databases.toml` and run `chmod 600 ~/.config/google-lm/databases.toml` |
| `config.models` | Host | When `models.toml` is present, it is owned by the current user and mode `0600`; when absent, automatic CLI/API model discovery is active | Run `chmod 600 ~/.config/google-lm/models.toml`, or remove an empty `models.toml` to use discovery (`models.toml.example` holds the template) |
| `config.service.env` | Host | When `service.env` is present, it is owned by the current user and mode `0600` | Run `chmod 600 ~/.config/google-lm/service.env` |
| `config.registry` | Host | `databases.toml` parses cleanly and lists configured notebooks (`warning` when 0 notebooks are registered) | For cloud, run `glm cloud create <slug> --profile <profile> --title "<title>"`. For local, register the notebook, provide its configured password and export the admin password, then run `glm db bootstrap <slug> --admin-user SYSTEM --admin-password-env GLM_ORACLE_PASSWORD` and `glm db init <slug> --title "<title>"` |
| `config.notebook` | Host | The `--notebook SLUG` requested on the command line is registered in `databases.toml` | Run `glm db list` to inspect registered notebook slugs |
| `config.credentials` | Notebook | Database password (`password_env` / `password_file`) and optional PEM wallet (`wallet_dir` mode `0700`, `ewallet.pem` and `tnsnames.ora` mode `0600`, `wallet_password_env` / `wallet_password_file`) open without interactive prompting | Set the password and wallet password variables in `service.env`, ensure `ewallet.pem` and `tnsnames.ora` are mode `0600` in a `0700` wallet directory, or run `glm cloud wallet <slug>` |
| `database.duplicate` | Notebook | The notebook ID is not registered under different connection settings | Remove the duplicate notebook entry from databases.toml |
| `database.connection` | Notebook | Connects in `python-oracledb` thin mode and measures round-trip latency | Verify `dsn`, `user`, password, and wallet; if a cloud database is stopped, run `glm cloud start <slug>` |
| `database.schema` | Notebook | `schema_migrations` matches the installed code with no pending, unknown, or modified migrations | Stop the service, run `glm db migrate <slug>` (or `glm db migrate --all`), then start the service |
| `database.privileges` | Notebook | Application user has required grants (`DB_DEVELOPER_ROLE`, `CTXAPP`) | Run `glm db bootstrap <slug> --admin-user SYSTEM --admin-password-env GLM_ORACLE_PASSWORD` (local; `--admin-user ADMIN` on Autonomous Database) to grant `DB_DEVELOPER_ROLE` and `CTXAPP`; `glm db check <slug>` only reports them, to confirm after the grant |
| `database.vector_type` | Notebook | A vector value can be built in the database | Use Oracle AI Database 26ai (23.26+) and run `glm db check <slug>` |
| `database.oracle_text` | Notebook | Oracle Text `WORLD_LEXER` preference (`GLM_LEXER`) is present | Investigate and repair the missing or invalid `GLM_LEXER` preference manually |
| `database.model_present` | Notebook | In-database ONNX model (`GLM_MULTILINGUAL_E5_SMALL`) is present by name in `USER_MINING_MODELS` | Run `glm db reembed <slug> --embedding oracle_onnx` with a worker; only if that job fails with "No active embedding set", run `glm db init <slug> --title "<title>"` |
| `database.job_handlers` | Notebook | Every queued or scheduled job kind in the database has a registered handler in this release | Upgrade to the release that defines the job kind and restart the service |
| `database.text_index` | Notebook | Oracle Text index (`CHUNKS_TEXT_IDX`) is valid with 0 pending rows and 0 `CTX_USER_INDEX_ERRORS` | Inspect `CTX_USER_INDEX_ERRORS` and synchronize `CHUNKS_TEXT_IDX` with `ctx_ddl.sync_index` |
| `database.storage` | Notebook | Used segment storage vs the smaller of the database quota and `quota_gb` (`warning` at >= 80%; database quota is `unknown` when it cannot be read) | Export backups and remove unneeded sources before the quota fills, or adjust `quota_gb` in `databases.toml` |
| `database.pool_budget` | Notebook | Configured service and client pools plus one diagnostic session stay at or below 80% of `GLM_SESSION_LIMIT` (default 30) | Reduce configured pool sizes or process counts in `service.env` |
| `database.sessions` | Notebook | Active database sessions vs `GLM_SESSION_LIMIT` (`warning` at >= 80% or when session view is unavailable) | Close unused client connections or lower `GLM_POOL_MAX` |
| `database.inactivity` | Notebook | Estimates the 7-day Always Free inactivity window reset by this connection | Informational (`ok`); keep the service running or run `glm cloud start <slug>` if stopped after 7 idle days |
| `work.worker` | Notebook | Worker heartbeat (`ops_worker.seen_at`) recorded within the last 3 minutes (180 s) | Start or restart the service (`glm up` or `glm service restart`) and inspect `glm service logs` |
| `work.waiting` | Notebook | Queued jobs waiting (`warning` when the oldest waiting job exceeds 300 s) | Check worker logs and database connectivity |
| `work.expired` | Notebook | No running jobs have expired leases (`lease_until` in the past) | Ensure `glm up` or `glm worker` is running so expired leases are recovered |
| `work.overdue` | Notebook | No enabled schedules are overdue by more than 5 minutes | Ensure the worker is running and inspect schedule handlers in `glm service logs` |
| `work.streaming` | Notebook | No answers have been stuck in `streaming` state for over 10 minutes | Inspect API logs and cancel the affected answer before retrying |
| `work.failed` | Notebook | No jobs failed in the last 24 hours | Inspect failed jobs in **Activity** and fix the underlying cause before retrying |
| `channels.bindings` | Notebook | Every active chat binding in `channel_bindings` refers to an account configured in `channels.toml` on this host | Configure the missing account under `[accounts.<name>]` in `~/.config/google-lm/channels.toml`, or remove the binding with `glm channel unbind <slug> <binding-id>` |
| `service.clock` | Notebook | Host UTC clock and Oracle `SYSTIMESTAMP` differ by at most 300 s | Enable NTP time synchronization on the host (`sudo timedatectl set-ntp true`) |
| `service.clock_local` | Host | Host UTC clock has a plausible year (>= 2026) | Enable system clock synchronization |
| `service.public_url` | Host | `GLM_PUBLIC_URL` is configured whenever `GLM_HOST` is not a loopback address | Set `GLM_PUBLIC_URL` to the external HTTPS origin in `service.env` |
| `service.trusted_proxies` | Host | When `GLM_PUBLIC_URL` starts with `https://`, `GLM_TRUSTED_PROXIES` is non-empty so forwarded HTTPS headers are honoured | Add `GLM_TRUSTED_PROXIES="127.0.0.1"` (or your proxy IP/CIDR) to `~/.config/google-lm/service.env` |
| `service.authentication` | Host | `GLM_OWNER_TOKEN` is set and `GLM_AUTH_DISABLED=false` whenever listening publicly or when `GLM_PUBLIC_URL` is set | Set `GLM_OWNER_TOKEN` and `GLM_AUTH_DISABLED=false` in `~/.config/google-lm/service.env` |
| `service.session_secret` | Host | `GLM_SESSION_SECRET` is set for persistent, shared browser sessions | Set an independent random `GLM_SESSION_SECRET` in the private `service.env` |
| `service.owner_token_length` | Host | A configured owner token has at least 32 characters | Replace a short owner token with a long, randomly generated value |
| `service.web` | Host | Built `index.html` exists and `build-info.json` commit matches the installed Python package commit | Run `deploy/build.sh` or `./deploy/install.sh` from the repository checkout |
| `service.units` | Host | When managed systemd unit files are installed, their contents match what this release renders | Run `glm service refresh` (or `glm service refresh --system`) |
| `service.embedding_file` | Host | When cached `multilingual_e5_small.onnx` is present, its SHA-256 checksum matches; if not downloaded yet, notes that `glm db init` will fetch it | If corrupted, remove the cached file under `~/.cache/google-lm/models/` and run `glm models fetch` |
| `service.disk` | Host | Filesystem containing `GLM_SPOOL_DIR` has at least 1 GiB free (`warning` below 1 GiB) | Free at least 1 GiB on the spool filesystem or point `GLM_SPOOL_DIR` at a larger disk |
| `service.backup` | Host | When `GLM_BACKUP_DIR` is set, verifies each configured notebook has a `<slug>-YYYYMMDDTHHMMSSZ[-N].glma` file at most `GLM_BACKUP_MAX_AGE_HOURS` (36 h) old; verifies file and record checksums within the deadline; no restore drill | Run `glm archive backup --all --dir "$HOME/.local/share/google-lm/backups"` and check `glm service status` |
| `service.api` | Host | Local API `/api/v1/health` and owner `/api/v1/system/doctor` respond and match the installed commit | Start or restart the service (`glm up` or `glm service restart`) so the running API matches the installed release |
| `models.config` | Host | `models.toml` profiles and defaults parse, or (when `models.toml` is absent) CLI/API discovery finds at least one signed-in runner (`claude`, `codex`, `agy`, `grok`) or API key | Sign in to `claude`, `codex`, `agy`, or `grok`, or copy `models.toml.example` to `models.toml` and configure a profile |
| `models.profile.<name>` | Host | Each profile's CLI runner is on `PATH` or its `api_key_env` variable is set. The input limit covers the fixed chat instructions | Install the CLI runner and sign in, set the key named by `api_key_env` in `service.env`, or increase `max_input_tokens` |
| `models.response.<name>` | Host | When `--models` is passed, the profile streams a response within `GLM_DOCTOR_MODEL_SECONDS` (`warning` if the `fast` slot takes > 2 s) | Verify the runner login or API key, or choose a lower-latency profile for the `fast` slot |
| `deadline` | Host | Overall diagnostic run completes within `GLM_DOCTOR_TOTAL_SECONDS` | Check network reachability and run `glm doctor --notebook <slug>` for the slow database |
