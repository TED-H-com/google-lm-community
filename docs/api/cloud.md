# Cloud notebook API

All three routes use the foundation owner authentication (`GLM_OWNER_TOKEN`). Notebook tokens are
rejected, even with every notebook scope. The existing local-only `GLM_AUTH_DISABLED=1` setting also
applies. The OCI SDK is optional: install `google-lm[cloud]` or `uv sync --extra cloud`.

| Method and path | Behavior |
| --- | --- |
| `GET /api/v1/cloud/profiles` | OCI config profiles (`?names_only=true` skips network probes), tenancy name/OCID, home region, 26ai eligibility/source, free slots used/available/`free_limit`, per-profile `error` and `error_code` |
| `GET /api/v1/cloud/databases?profile=P&all_compartments=false` | Databases in each selected profile's home region; root compartment by default, accessible descendants when requested |
| `POST /api/v1/notebooks/{nb}/cloud/start` | Verify registry OCID/compartment and matching `google-lm-slug` tag, read the provider's current `is_free_tier`, request start if stopped and Always Free, wait until available; repeated start is safe. A database that is not Always Free returns 409 `cloud_start_failed` unless the query is `allow_paid=true` |

GET responses use `{"items": [...], "next_cursor": null}`. OCI pagination is exhausted internally;
this version returns the complete result. Database objects expose `id`, `compartment_id`, `display_name`,
`db_name`, `db_version`, `lifecycle_state`, `is_free_tier`, `tags`, `profile`, `region`,
`registered_slug`, `storage_used_bytes`, `storage_error`, `storage_error_code`, `stop_reason`, `stops_at`, `deletes_at`,
`maintenance_begin`, `maintenance_end`, `notices`, and an optional `etag`.
Storage is foundation SQL segment accounting for a registered, available database; otherwise it is
null with an explanation. Null lifecycle dates mean the service reported no scheduled deadline.
No password, SDK request body, or wallet content is returned.

Start returns a database object and clears `cloud.autostart = false` only after the database
reaches AVAILABLE. Failed starts retain the manual stop intent. The service reads the provider's
current `is_free_tier` flag before starting. Worker autostart never opts into charges. If the
provider cannot be reached, the worker logs that the Always Free status is unknown and stops there.

When the flag is false and the owner has not supplied `allow_paid=true`, the server returns
HTTP 409 with this `application/problem+json` body.

```json
{
  "type": "urn:google-lm:cloud:paid-start-refused",
  "title": "Cloud start failed",
  "status": 409,
  "detail": "Database is not Always Free; pass --allow-paid or allow_paid=true to start it / 資料庫不屬於 Always Free；若要啟動，請加上 --allow-paid 或設定 allow_paid=true",
  "code": "cloud_start_failed"
}
```

Check `type` before offering a paid start. Other start conflicts share the same status and code.
Known passwords are replaced by `***` even if they occur in the refusal sentence. The web shows
`glm cloud start <slug> --allow-paid` in the owner's language and leaves the decision to the owner.
An API client can repeat the POST with `?allow_paid=true` after explicit approval.

For every other `CloudError` on these three routes, the response uses the fixed detail
`Cloud operation failed; check the server log. / 雲端作業失敗，請查看伺服器日誌。`.
The server logs provider diagnostics. For start failures, stored passwords are masked before
the 300-character diagnostic limit is applied. Ownership and lifecycle conflicts return 409,
and discovery failures return 503. Unknown notebooks return 404. A start timeout returns 504
`cloud_start_timeout` with its own message. Check status before retrying because the provider
may already have accepted the start. Start measured 40 seconds in the reviewer's San Jose run.
Clients should allow for the configured lifecycle wait timeout.

`GET /api/v1/notebooks` adds nullable `cloud_state`, `cloud_notice`, `cloud_stop_reason`, `cloud_stops_at`,
and `cloud_deletes_at` fields to `DatabaseInfo` for an unreachable registered cloud notebook. Hints run concurrently with database probes and have their own
5-second timeout. A non-AVAILABLE cloud lifecycle state wins the race and cancels the SQL probe;
a successful SQL probe returns immediately without waiting for the cloud. A failed SQL probe waits
only for the hint's remaining deadline. `UNKNOWN` is valid when the SDK/API is slow or absent.
Each entry's result is cached in the registry process for `GLM_READINESS_TTL` and cleared by
`registry.invalidate(slug)`, connection changes, and start/stop. `DatabaseInfo.state` retains exactly
the foundation's existing closed set; cloud states are never added to it. For entries marked
`cloud.autostart = false`, STOPPED notices say `Stopped with glm cloud stop; run glm cloud start <slug>`.
The status/list object shape is unchanged. No cloud operation starts a
notebook merely because it is listed. Local notebook behavior and pagination remain unchanged.

There are deliberately no HTTP create, stop, wallet, or delete routes. Lifecycle deletion requires
`glm cloud delete <slug> --confirm-database-name <exact-name>` in the CLI.

See [CLOUD.md](../CLOUD.md) for configuration, regional eligibility, resumption, and worker autostart
semantics. The client extension boundary is `glm.cloud.client.CloudClient`; `CloudService` accepts an
async factory for deterministic state-transition testing. SQL due-time lookup lives in `glm.db.cloud`.

Cloud start failures belong to the start response (`cloud_start_failed` or
`cloud_start_timeout`), not registry readiness. Registry listings always describe
the current cloud state; they keep no process-local history of failed commands.
After a server restart, a stopped database still shows Stopped and can be started;
the initiating browser can retain its last command error briefly across reloads.
A different browser cannot recover that prior command detail. For older 409
`cloud_start_failed` responses with a missing or `about:blank` type, the web falls back
to checking for `not Always Free` in the detail. Unknown limits, including `free_limit`,
are null. The browser polls at five-second intervals for at most fifteen minutes;
a timeout stops automatic polling, preserves the latest server status, and offers
an explicit status refresh. A STARTING database is never relabeled as stopped.
