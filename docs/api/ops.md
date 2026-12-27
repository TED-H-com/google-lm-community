# Operations and diagnostics API

All operations endpoints are read-only and never expose database passwords, wallet contents, model
API keys, or access token secrets.

| Method and path | Auth | Behavior |
| --- | --- | --- |
| `GET /health` | None | Liveness probe (`{"status": "ok"}`) |
| `GET /api/v1/health` | None | Foundation liveness probe (`{"status": "ok"}`) |
| `GET /api/v1/system/doctor?notebook=SLUG` | Owner (`GLM_OWNER_TOKEN` or owner session cookie) | Build identity and concurrent, time-bounded installation and notebook diagnostics |

## `GET /api/v1/system/doctor`

Runs the same configuration, database, worker, and service checks as `glm doctor` (excluding paid
`--models` probes, which are only run explicitly from the CLI). Each check has a per-check timeout
(`GLM_DOCTOR_CHECK_SECONDS`, default 3 s) and the entire request has a total deadline
(`GLM_DOCTOR_TOTAL_SECONDS`, default 12 s). Notebook databases are inspected concurrently using a
dedicated single-session diagnostic pool (`pool_max=1`) so an unresponsive database cannot starve
request pools or block diagnostics for healthy notebooks.

Optional query parameter:

- `notebook`: restrict database and worker checks to a single registered notebook slug.

This example shows a `200 OK` response with illustrative build metadata.

```json
{
  "version": {
    "version": "1.1.0",
    "commit": "ef37b90bd43be4c54bf1f0637209da919a5dafbd",
    "built_at": "2026-11-10T14:00:00+00:00",
    "web_built_at": "2026-11-10T14:00:00+00:00",
    "web_commit": "ef37b90bd43be4c54bf1f0637209da919a5dafbd"
  },
  "checked_at": "2026-11-10T14:37:26.867500Z",
  "duration_ms": 150.7,
  "ok": true,
  "checks": [
    {
      "id": "database.connection",
      "status": "ok",
      "notebook": "research",
      "message": {
        "en": "Oracle 23.26.3.0.0; round trip 1.2 ms",
        "zh-Hant": "Oracle 23.26.3.0.0；往返 1.2 毫秒"
      },
      "action": null,
      "metrics": {
        "round_trip_ms": 1.2,
        "database_version": "23.26.3.0.0"
      }
    }
  ]
}
```

Every check where `status` is `"warning"` or `"failure"` includes a bilingual `action` object
(`{"en": "...", "zh-Hant": "..."}`) with a single-sentence remediation instruction. `ok` is `true`
when no check has `status == "failure"`.

## Build identity in `GET /api/v1/system/doctor`

Both `/health` and `/api/v1/health` return `{"status": "ok"}` and nothing else. Build identity is
exposed only to the owner under `version` in `GET /api/v1/system/doctor` (and locally via
`glm version`):

- `version`: installed Python package version (`1.1.0`).
- `commit`: git commit SHA stamped at build time (or resolved from `.git` in a development checkout).
- `built_at`: UTC ISO-8601 timestamp when `deploy/build.sh` stamped the release (`null` in an unstamped checkout).
- `web_built_at`: UTC ISO-8601 timestamp from `build-info.json` outside `web_dist` (`null` if web assets are not built).
- `web_commit`: git commit SHA from `build-info.json` outside `web_dist` (`null` if web assets are not built).

## Proxy and audit client address

When `GLM_TRUSTED_PROXIES` lists trusted proxy IP addresses or CIDRs (comma-separated; empty by
default, trusting no peer), `ProxyMiddleware` accepts `X-Forwarded-For`, `X-Forwarded-Proto`, and
`X-Forwarded-Host` from those peers and records the resolved client IP address in
`audit_log.detail.client_ip`.

## Authentication while a notebook is unavailable

Notebook token checks fail closed when a credential cannot be verified: unknown
notebooks and databases that cannot verify the presented token return the same `401`
as an invalid password or token across REST, MCP HTTP, OpenAI-compatible requests
and Joplin DAV, including when readiness succeeded but the token query fails. Joplin
keeps its Basic challenge and plain-text response; it does not accept the owner
credential. On REST, only the owner receives notebook-state details (404/409/503). On
MCP HTTP, OpenAI-compatible routes and Joplin DAV, a credential that was verified and
has the required scope receives the readiness answer (`503` with a stable
`notebook_<state>` code, and `Retry-After` only when waiting can help, so clients
retry instead of reporting a wrong password; a stopped database is an ordinary case).
Logs identify the failed check/state without token material. Browser sign-in also
refuses an unverifiable token or unready notebook; an existing browser session
reports `authenticated:false` if its notebook token can no longer be checked.

No inbound RSS/feed route accepts notebook tokens in this revision: learning feed
watches fetch external feeds. Channel webhooks use account secrets/signatures and
management requires the owner; neither authenticates with a notebook token.
