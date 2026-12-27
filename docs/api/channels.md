# Messaging channels

Migrations `045_channels.sql` and `046_channel_selection.sql` add notebook-local bindings,
hashed pairing codes, receipts, notifications, delivery logs and persisted selection state.
`047_channel_reconcile.sql` installs five-minute recovery of inboxes left behind by terminal jobs.
Apply migrations before starting processes.
Credentials remain exclusively in `GLM_CHANNELS_FILE` (default
`~/.config/google-lm/channels.toml`); account projections never include them.

## Management API

All management routes require **owner** authentication, including browser owner sessions with the
existing `X-GLM-Request: 1` CSRF header. Notebook read/write tokens cannot grant channel access.
Lists use `{items, next_cursor:null}`. Normal problem+json errors apply.

| Method | Path under `/api/v1` | Body/result |
| --- | --- | --- |
| GET | `/channels/accounts` | `{name,channel,mode,healthy:null,bot_name,webhook,detail}` per configured account; `?check=true` performs bounded platform checks concurrently. Telegram checks only `getMe` and `getWebhookInfo`, never `getUpdates`. |
| GET | `/notebooks/{nb}/channels` | Active bindings with `id,account,channel,chat_id,chat_title,role,language,selected_at,last_activity,deliverable,thread_id,model_profile,revoked_at,active_job`. |
| POST | `/notebooks/{nb}/channels/pair` | `{account,role:"reader"|"writer",ttl_seconds:900}` → 201 `{code,message,expires_at}`. TTL 60–86400 seconds. Plaintext code is returned once; Oracle stores SHA-256 only. |
| POST | `/notebooks/{nb}/channels/bind` | `{account,chat,title?,role?,language?:"en"|"zh-Hant"}` → 201 binding. Rebinding explicitly restores a revoked/undeliverable binding, but not deliveries canceled by revocation. |
| PATCH | `/notebooks/{nb}/channels/{id}` | `{role}` → binding. |
| DELETE | `/notebooks/{nb}/channels/{id}` | 204; revokes access, cancels its active channel work, and suppresses pending deliveries, preserving history. |
| POST | `/notebooks/{nb}/channels/{id}/test` | 202 job; queues a localized `channel.notify`, does not wait for delivery. |

The feature mounts a settings section without modifying the shared web registry. Citation links open
`/n/{slug}/passage?source=ID&version=N&start=N&end=N`, which uses the existing authenticated
source viewer. Ranges are **Unicode code points**, including emoji and astral Han characters. The
viewer performs the UTF-16 conversion and keeps the cited source version pinned.

## Ingress

Platform webhooks mount outside `/api/v1`:

- `POST /channels/telegram/{account}`: Telegram Update JSON;
  `X-Telegram-Bot-Api-Secret-Token` must match the configured secret.
- `POST /channels/line/{account}`: LINE event envelope; `X-Line-Signature` is base64 HMAC-SHA256 of the
  **original request bytes** with the channel secret. An event with a timestamp over one hour old is
  acknowledged with state `ignored` and is not executed.
- `POST /channels/webhook/{account}`: normalized JSON below. Send either
  `Authorization: Bearer SECRET` or both `X-GLM-Timestamp` (Unix seconds, within 300 seconds) and
  `X-GLM-Signature: sha256=HEX`. The HMAC-SHA256 input is `timestamp + "." + raw_body`.

```json
{
  "id": "stable-message-id",
  "chat": "chat-123",
  "user": "user-456",
  "text": "What did the study find?",
  "language": "zh-Hant",
  "group": false,
  "addressed": true,
  "attachments": []
}
```

`id` is required: retries must reuse it. `chat` is required, at most 100 characters; `text` is at most
16,000 code points. An attachment is `{id,filename,media_type,size?,url}` (up to ten). The request body
is bounded to 1 MiB. Attachment URLs use the ingestion fetcher's public-address/DNS-pinning rules;
only trusted operator configuration can enable private URLs. Limits apply to declared size, streamed
bytes, and aggregate downloaded bytes. Unknown chats receive only pairing instructions; binding scans are rate-limited
in memory. Unaddressed group messages are ignored before authorization or processing.

Platform attachment downloads decode gzip/deflate incrementally before applying
their streamed byte limit. Stacked encodings are supported; other content
encodings are rejected.

平台附件下載會逐步解壓縮 gzip／deflate，再套用串流位元組限制。支援多層編碼；
其他內容編碼會遭拒絕。

Platform routes acknowledge only after every message in a delivery has a committed receipt,
a reply accepted by the platform, or a logged permanent delivery failure (the chat cannot receive).
Ignored messages, including LINE events over one hour old, are also acknowledged.
If this event's receipt lookup receives a notebook answer during a partial outage,
a proven no-write message may be declined even after delivery is deferred;
current unreachable marks and registry generations are checked even with a cached outage result.
Absent those outcomes, total outages, transient reply failures (including `/pair`) and the
128-active-attempt limit leave the delivery unacknowledged: HTTP 503 or a retained Telegram polling offset. At `GLM_CHANNEL_LOOKUP_TIMEOUT` (2 seconds), HTTP returns 503 if no notebook answered this event’s
receipt lookup, or acceptance has started and is still pending. Once this lookup actually received
an answer, read-only lookup, command resolution and a proven no-write decline may continue within a
fixed deadline: the original lookup start plus `GLM_CHANNEL_DATABASE_TIMEOUT + GLM_CHANNEL_LOOKUP_TIMEOUT`
(60 + 2 seconds by default). Ordinary scanning still uses the original database budget; `/pair` and
`/use` stop scanning at the short deadline. The final lookup-timeout allowance bounds completion;
it is not a new budget per notebook, event or retry. Batch attempts wait concurrently, and redelivery
reuses each active attempt’s original deadline. Entering acceptance wakes the HTTP waiter and ends
this extension; a healthy `/pair` can therefore complete after HTTP has returned 503, with its receipt
confirmed on redelivery. The HTTP deadline never cancels a commit. Polling waits for the outcome.
A partial-outage decline completed within the budget returns 200 on Telegram/LINE and 202 on generic
`wait=false`; client/network cancellation or a slow/uncertain write still requires retry.

Telegram polling preserves order within each chat (callbacks use their message's chat; an
unreadable chat gets its own update identity). After a retryable failure, later updates from
other chats in the same fetched batch still run in that pass. The account waits once afterward,
for the larger of its exponential backoff and every deferred error's `retry_after`; stopping
interrupts that wait. An attempt that has not returned still occupies the poller; this is not
concurrent acceptance. Unexpected errors retain the three-attempt limit; skipping an update,
including malformed input, requires a committed audit record.

The offset advances only through the finished prefix of the fetched updates, including gaps in
Telegram IDs. A separate per-account in-memory done set skips finished updates above the first
unfinished one and retains their acknowledgement data until the offset passes. For the current
`getUpdates(limit=100)` window, it holds at most 100 entries during a pass, at most 99 behind an
unfinished head. It also keeps at most **100 completed updates outside the current window**,
including updates completed from retained memory, so a reappearance does not repeat a reply or
poison-update audit. Their runtime outcomes stay unacknowledged until the offset passes their IDs.
The done set has no time-based expiry and does not share the 128-result/300-second cache limit below.
When its outside-window limit is reached, it forgets the oldest completion with a DEBUG log;
this is acceptable because Telegram had already dropped that update. Telegram chooses a random
next ID after a week idle, so the offset may never pass an old ID: the bound guarantees finite memory.
To handle that ID restart, the poller sends an offset only when confirming a newly finished prefix
(retrying failed requests), otherwise omits it, and rebases on any returned ID below the last
successful confirming offset, logging INFO and discarding old outside-window completions while
keeping unfinished retained work first.
If the first update is still returned unfinished and the other 99 are done, newer updates cannot
be fetched safely. The runner keeps the offset, reports
`window_stalled:<update_id>` through its account state log, and logs WARNING once per stall with
the held ID and elapsed hold time. It never advances the offset to escape a full window.

The poller also keeps the payload and retry count of every fetched unfinished update, including
followers blocked in their chat. If Telegram stops returning one (for example, after its roughly
24-hour retention), the poller considers retained updates first, in first-seen order, then the
current window in Telegram's returned order. A known older unfinished head still blocks its
same-chat followers. Retained updates are not sorted by ID because of Telegram's random ID restart;
other chats continue. That dropped update no longer holds Telegram's offset.
Each transfer to process-only memory logs WARNING once with the update ID, chat key and hold age,
explicitly warning that a restart loses it. Account state strings include `retained=N`, the count
of these dropped updates. This separate memory holds at most **100 updates per account**, in
addition to the current window of at most 100; if another would exceed it, the oldest fetched
update is given up with a WARNING naming it as lost, including its ID, chat key and age.
This is bounded memory, not a durable queue. A restart loses these saved payloads; updates
Telegram has actually expired cannot be redelivered. The transfer warning records that risk when
memory takes over.

Restart also loses the done set. Updates Telegram still retains can replay with these outcomes
(receipts must still exist in the accepting notebook):

| Previous outcome | On replay after restart |
| --- | --- |
| Accepted question | Reuses the receipt and inbound job; no second question job. |
| Successful `/pair` | Within the scan allowance, reuses the receipt; no code redemption or queued reply repeated. |
| Successful `/use` | Within the scan allowance, reuses the receipt; no selection or queued reply repeated. |
| `/pair` or `/use` replay beyond the chat/account scan allowance | Each excess command gets one “try again in a minute” notice with receipts, jobs and selection unchanged; the limiter deliberately precedes receipt lookup to bound notebook scans. |
| Unpaired prompt | No receipt; the prompt can appear once more. |
| Outage decline | No receipt; the decline can appear once more, or recovery can allow acceptance. |
| Unconfirmed notice | If the transaction committed, its readable receipt prevents another acceptance. Without a receipt, a fresh attempt can send another notice or reach a new outcome. |

A pending notice sent while acceptance is still running is also process-local and can repeat.
Repeated restarts can repeat these receipt-free outcomes again. Receipt retention, notebook
switching, and the outbound send/record crash window described below still apply; polling does
not promise exactly-once delivery across restarts.

A failed transaction or lost commit acknowledgement may leave acceptance unconfirmed. The runtime
sends the `retrying` notice, never a decline; an accepted notice (or permanent send failure) is an
outcome under the rule above. Unknown message keys are retained separately in process, at most 128
for 300 seconds. While their notebook is unreachable, replays stay unconfirmed; once reachable, its
receipt decides. Expiry, eviction or restart permits fresh processing.

One HTTP request observes all events in a LINE batch together; their deadlines are not added.
If any event lacks an outcome when its waiting budget ends, the whole request is left to redelivery.
A 503 or caller cancellation defers every unfinished attempt. An explicitly proven no-write decline
may still finish, including `/pair` of a missing notebook and `/use` of an unavailable notebook;
a deferred LINE decline clears its reply token and uses push. A possible commit is never treated
as a decline. `/pair` first reads whether a usable code exists; a positive hint is still validated
and locked by redemption in the receipt transaction. Only a successfully completed no-target
transaction can resume no-write resolution; an exception after acquisition stays uncertain.
Outcomes already reached or completed later
(including a reply already being sent) acknowledge one redelivery. Only a successful whole-delivery
acknowledgement consumes them. This process-local cache holds at most 128 results for 300 seconds;
expiry, eviction or restart permits fresh processing. It is not a durable queue or a guarantee that
the platform will keep retrying. Concurrent deliveries share active attempts within the process.

Enable LINE webhook redelivery; generic webhook callers retry the same events with the same IDs.
Pending notices ask the person to send again if no reply arrives within a few minutes; no pending
notice starts after a decline has been decided. LINE uses push to preserve its one-shot reply token.
When the binding language cannot be read, LINE declines (including `/pair`) use both languages;
Discord does too unless the event specifies Traditional Chinese. Discord gateway events have no
redelivery and decline only when acceptance is known not to have occurred; immediate replies use
the same platform limits and splitting as queued replies, and their response `parts` reflect that
split. Slash-command replies are ephemeral.
The Discord HTTP bridge follows the HTTP rules above. Once a
receipt commits, `channel.inbound` owns processing and retries.
A notebook with a binding or receipt for this chat counts as missing if it is reachable but
not ready, for example while it needs a migration. The gateway leaves it unchanged.
聊天綁定或收據所在的筆記本若可連線但尚未就緒（例如仍需遷移），查詢時視為沒有回應，閘道不會寫入該筆記本。

Receipt scans reuse a found `(account, chat, id)` receipt even after switching notebooks or removing a
binding, subject to the stale-selection limit below. If the responding notebook's current selection
is older than 24 hours, or the event has a platform time later than that selection by more than 10
seconds, the scan can skip peers that fail or have not answered and proceed with that binding. The 10
seconds covers the difference between the platform clock and the clock that wrote the selection. A
notebook counts as not answering after `channel_lookup_timeout` (2 seconds by default,
`GLM_CHANNEL_LOOKUP_TIMEOUT`, at most 10): while a notebook accepts connections and sends nothing,
each message that takes this shortcut waits that long. A selection younger than 24 hours whose event
has no platform time or falls within those 10 seconds does not take that shortcut. When a notebook is
missing, at least one notebook answered, no receipt was found and the shortcut does not apply, a
message other than `/pair` or `/use` is declined: the unavailable reply is sent, nothing is written
in any notebook, and the missing notebooks are marked unreachable. The reply offers `/use` for
notebooks that answered and hold a binding of the chat only when none of those bindings is selected.
That decline is acknowledged, as for every other declined message. A notebook that accepts
connections and sends nothing is waited out to the end of `channel_database_timeout` before the
decline, because the message cannot be placed without it. The delivery stays unacknowledged only when no notebook answered. `/pair` and `/use` are not held
while a notebook is missing: the lookup waits at most `channel_lookup_timeout`, returns a receipt
when a notebook that answered holds one, marks the missing notebooks unreachable, and lets the
command continue. The receipt is written in the notebook the command names, in the transaction that
redeems the code or selects the binding, and that flow looks for the receipt there before it acts.
A code or a name that belongs to a missing notebook is unavailable, and the code is not used up.
Selection
age is used conservatively: switching back to an older binding starts the 24-hour period again. This
assumes platform redelivery lasts at most 24 hours; generic webhook callers must also retry within that
window. There is no cross-notebook receipt index or atomic cross-database acceptance. Receipts are
retained for at least 24 hours.

切換筆記本或解除綁定後，查到的收據仍會沿用，但須注意下述舊選擇的限制。可連線筆記本的目前選擇超過 24 小時，或事件帶有平台時間且比該選擇晚超過 10 秒時，收據查詢可略過失敗或尚未回應的其他筆記本；這 10 秒涵蓋平台時鐘與寫入選擇時間的時鐘差。筆記本在查詢開始後經過 `channel_lookup_timeout`（預設 2 秒，`GLM_CHANNEL_LOOKUP_TIMEOUT`，最多 10 秒）仍未回應才視為尚未回應，當某本筆記本接受連線卻不傳送任何資料時，走這條捷徑的每則訊息都會等候這段時間。選擇未滿 24 小時且事件沒有平台時間或落在這 10 秒以內時，不走這條捷徑。若此時仍有筆記本無法查詢、至少有一本已回應、沒有找到收據，而且這不是 `/pair` 或 `/use`，訊息會被拒絕：送出無法連線的回覆、不在任何筆記本寫入，並把沒有回應的筆記本標成無法連線。只有當已回應的筆記本都不持有選用中的綁定時，回覆才為持有綁定的筆記本提供 `/use`。這則拒絕會像其他已拒絕的訊息一樣確認收件。接受連線卻不傳送資料的筆記本會等到 `channel_database_timeout` 才拒絕，因為少了它這則訊息無法歸位。只有完全沒有筆記本回應時，才不確認收件。`/pair` 與 `/use` 不因有筆記本無法查詢而停下：查詢最多等候 `channel_lookup_timeout`，若已回應的筆記本持有收據就交回該收據，把沒有回應的筆記本標成無法連線，然後讓指令繼續。收據寫在指令所指定的筆記本，與兌換配對碼或選用綁定同一筆交易，而且該流程在動作前會先在那本筆記本查收據。屬於沒有回應的筆記本的配對碼或名稱，回答無法連線，配對碼不會被用掉。切回舊綁定會重新計算 24 小時。此規則假設平台最多重送 24 小時，通用 webhook 呼叫端也須在期限內重試；收據至少保留 24 小時，跨筆記本受理並非原子操作。

When a lookup sees selected bindings in multiple responding notebooks, it routes to the newest and
deselects the older bindings, breaking equal-time ties by binding ID. The gateway remembers missed
peer deselections in memory and retries them in the background or on the next lookup; this memory is
lost on restart. If a previous notebook was unavailable during a switch and recovers while the newly
selected notebook is unavailable, before the gateway has seen both respond (or after a restart), a
message can go to the previous notebook and a redelivered message can be processed twice.

查詢發現多本可連線筆記本同時選用時，閘道會選擇最新的綁定並取消較舊的選擇；時間相同時以綁定 ID 決定順序。閘道在記憶體中記住無法送達的取消選用，於背景或下次查詢時重試；重新啟動會清除這份記憶體。若切換時原筆記本無法連線，之後原筆記本恢復而新筆記本無法連線，且閘道尚未看見兩者同時可用（或閘道已重新啟動），訊息可能送往原筆記本，重送的訊息也可能處理兩次。

`/notebooks` lists notebooks known to be bound to the chat and gives an unnamed notice when another
notebook cannot be checked. Unavailable responses omit a notebook name when its binding is unverified.
The generic webhook defaults to synchronous JSON: `{id?,state,response:{parts,suggestions?,...}}`;
an `unconfirmed` notice has no receipt ID.
`?wait=false` returns 202 once the delivery can be acknowledged, without waiting for job completion.
A job-completion wait exceeding `GLM_CHANNEL_SYNC_TIMEOUT` returns 202; retry
with the **same** message ID to retrieve the result. `Accept: text/event-stream` emits `accepted`,
`response` (including throttled `partial` text), then `completed` or `pending`, with heartbeats. A
client disconnect does not cancel the durable job; send `/stop` to cancel a generation.

Every outbound HTTP call and Discord SDK reply/followup has a total deadline of
`GLM_CHANNEL_OUTBOUND_TIMEOUT` (40 seconds), including response-body reads. Expiry is a transient
delivery failure. Pending notices are skipped and logged at 128 background tasks. `Runtime.close()`
waits at most `GLM_CHANNEL_SHUTDOWN_TIMEOUT` (5 seconds total): it reserves the final fifth (at most
one second) for cancellation and adapter cleanup, which also runs if close is cancelled. Unfinished
attempts and background tasks are cancelled. Shielded Oracle cleanup may continue afterward; this
bound covers the channel runtime, not registry/pool shutdown or process exit.

Outbound generic-webhook notifications POST `{id,chat,text,suggestions}` to `outbound_url`, with
`Idempotency-Key`, `X-GLM-Timestamp`, and the same HMAC framing. Verify before parsing; dedupe on `id`.
An account without `outbound_url` can use synchronous/SSE answers but cannot receive push notifications.

## Jobs and delivery contract

Other features need only enqueue this job in their own notebook transaction:

```python
await jobs.enqueue(conn, "channel.notify", {
    "target": "all",  # or one binding ULID
    "kind": "digest",  # learning digest; Studio uses job; unknown kinds are ordinary notices
    "title": "Today's digest",  # up to 1200 chars; shortened for display
    "body_markdown": "Evidence and citations [1]…",
    "link": None,
    "source_id": None,
    "artifact_id": None,
}, dedupe_key="digest:2026-11-10")
```

`channel.notify` saves the full notification and fans out durable `channel.deliver` jobs to active,
deliverable bindings. Its success means **queued**, not delivered. Each recipient/part has a delivery
record and predecessor ordering; successful parts are not resent on a normal retry. Temporary errors
use exponential backoff, respecting a longer platform `Retry-After`; 403/410 marks the binding
undeliverable. Permanent errors and exhausted retries remain in the delivery log. Delivery copies and
notification records have `provenance='derived'` and are never queried as independent evidence.
`/digest` returns the full latest `kind=digest` notification, including multipart digests (`job`,
`reminder`, `alert`, `test`, and unknown kinds are delivered without overwriting `/digest`).
Kinds accept 1–20 ASCII letters, digits, underscores, hyphens or dots. Titles stay literal even when
retrieved through `/digest`; the full title is stored and its displayed form is shortened.

Additional private job kinds: `channel.inbound` (serialized per binding through the queue),
`channel.source_ready` (observes ingestion without changing its implementation), `channel.deliver`,
`channel.deselect` (each selection atomically queues its own generation; unreachable peers retry
without consuming an attempt), and `channel.reconcile` (five-minute schedule, at most 100 terminal
inboxes per transaction, batched delivery/error receipts, then age-based pruning).
Peer deselection compares selection time and breaks exact-time ties by binding ID. Only this
notebook's binding ID is stored in its job payload; no row stores a peer notebook reference.
Receipts and captured source IDs commit together, preventing duplicate ingestion across a crash.
`source.ingest` payloads and dedupe keys are unchanged. Sources carry
`created_by="channel:<account>:<chat>"`, plus attachment metadata `channel_account`,
`channel_original_capture`, and `filename`. Ingestion records how the text was obtained in
`metadata.extraction` and keeps a transcribed voice message or a read photo `original`; channels do
not touch provenance.

Channel threads use the existing `Answers` service. Answers and references are rendered deterministically:
plain Telegram text with UTF-16 `entities` (no `parse_mode`), plain LINE/webhook text, escaped Discord text
with mentions disabled and source embeds. Tables become monospace-aligned text columns. Splitting respects
paragraphs, fenced code blocks, and whole Unicode characters, including Discord's escape expansion.
Suggestions use Telegram keyboards, LINE quick replies, or numbered replies. `/new` replaces the binding's
thread; `/stop` cancels only the active or head-of-line job while preserving any partial answer, citations,
and later queued questions. `/use` switches the chat's selected notebook immediately (`selected_at` updated,
`deselected_at` recorded on peer notebooks or propagated via `channel.deselect` when a peer is unreachable).
Removing a binding cancels its active channel work; `/unbind` therefore does not send a
confirmation after access is revoked. Preview messages, delivery sends and edits recheck the binding
before each platform call without holding a database lock across it. A message already on its way when
the binding is removed may still arrive.

External delivery is **at least once**: Telegram lacks a client-supplied delivery idempotency key, so a
crash after a successful send but before recording its remote ID may duplicate that message. Saved
remote IDs make subsequent edits replayable. LINE retry keys, Discord nonces (limited by the platform's
nonce window), and webhook idempotency headers reduce that window, but do not promise exactly once.
One polling process should own a Telegram account; do not poll the same bot from two deployments.

## Configuration and execution

See [the Chinese operator guide](../CHANNELS.md) for platform setup and complete examples.
Feature settings use the existing pydantic-settings library and `GLM_` prefix:

| Variable | Default | Purpose |
| --- | --- | --- |
| `GLM_CHANNELS_FILE` | `~/.config/google-lm/channels.toml` | Bot configuration; secrets support `env:NAME`. |
| `GLM_PUBLIC_URL` | unset | Browser citation links and Telegram webhook registration. |
| `GLM_CHANNEL_LOOKUP_TIMEOUT` | 2 seconds | Short HTTP wait and command/shortcut lookup deadline; also the completion allowance after a known-answer lookup's original database budget. |
| `GLM_CHANNEL_DATABASE_TIMEOUT` | 60 seconds | Readiness/binding and receipt scan, and ingress acquisition budget; independent of webhook wait. Database statements retain their own driver deadlines. |
| `GLM_CHANNEL_ROUTE_TTL` | 300 seconds | Fixed per-`Runtime` route cache lifetime before re-consulting notebook selections. |
| `GLM_CHANNEL_POLL_BACKOFF` | 1 second | Base delay for exponential account backoff (up to 60 seconds). |
| `GLM_CHANNEL_COMMAND_CHAT_LIMIT` | 10 | `/pair` and `/use` scans per chat per minute. |
| `GLM_CHANNEL_COMMAND_ACCOUNT_LIMIT` | 60 | `/pair` and `/use` scans per account per minute. |
| `GLM_CHANNEL_RETENTION_DAYS` | 30 days | Retention window before terminal inbox, delivery, and notification rows are pruned. |
| `GLM_CHANNEL_SOURCE_READY_MAX_AGE` | 600 seconds | Maximum age for `channel.source_ready` before reporting a processing timeout. |
| `GLM_CHANNEL_HTTP_TIMEOUT` | 30 seconds | Platform HTTP per-operation/inactivity timeout. |
| `GLM_CHANNEL_OUTBOUND_TIMEOUT` | 40 seconds | Total platform call deadline, including streaming bodies and SDK replies. |
| `GLM_CHANNEL_SHUTDOWN_TIMEOUT` | 5 seconds | Total Runtime.close() deadline, including adapter cleanup. |
| `GLM_CHANNEL_SYNC_TIMEOUT` | 55 seconds | Generic webhook JSON/SSE wait budget. |

Each `Runtime` instance maintains a 300-second fixed-TTL route cache (`_routes`, never extended on read)
and a one-second binding cache (`_bindings`); there are no process-global routing maps. Every accepted
action rechecks its live binding inside the selected notebook transaction; every processed action rereads
its current role. Receipt and binding lookups run concurrently with one `GLM_CHANNEL_DATABASE_TIMEOUT`
budget for the scan; an established selection can finish before an unresponsive peer.
HTTP waits use the delivery deadline described above; acceptance continues independently. Partial outages after
the receipt scan may prove a no-write decline, which can finish after deferral;
unconfirmed commits only receive a pending notice. Absent an
outcome, total outages, pending HTTP acceptance, transient reply failures and capacity rejection
preserve redelivery. The ten-second outage cache skips failed notebooks when resolving a route;
receipt scans attempt peers again, subject to the established-selection rule above. Discord gateway events have no redelivery and decline only when known not to be accepted
(naming `/use <slug>` when another paired notebook is reachable). API and worker pools use
`GLM_POOL_MAX` (default 4); standalone channel runners use `GLM_CLIENT_POOL_MAX` (default 2).

API 與背景工作程序使用 `GLM_POOL_MAX`（預設 4）；獨立頻道程序使用
`GLM_CLIENT_POOL_MAX`（預設 2）。

`glm channels run [--account NAME ...]` runs long polling and optional Discord gateways until SIGINT or
SIGTERM. Polling reloads account credentials between iterations; failing gateway startup reloads them
on retry. Restart the runner after changing account names or modes. Telegram
webhook accounts register their webhook and menus, then rely on `glm serve`. `glm channels check` and
`glm channel check` do not receive updates. Either command exits with a nonzero status when any
requested account is unhealthy. Server and worker processes also reload configuration when
`channels.toml` changes.

Adapters are auto-discovered modules in `glm/channels/adapters`, exporting `kind` and `build(Account)`.
They implement `Channel` (`receive`, `send`, `edit`, `typing`, `download`, `check`, capabilities).
A new gateway adapter may expose `run(service, account_name, stop_event)`; HTTP adapters may use the
generic HMAC/bearer ingress. No central registration list is required.

## Validation boundary

Tests use local fake Telegram, LINE, Discord REST/gateway events, webhook, and transcription endpoints
and real disposable Oracle schemas. The process transcript starts the real CLI processes against the
fake Telegram peer. No real platform account or cloud service is contacted. Image extraction is
unconfigured in the base: photographs are retained as sources and report a processing failure. Voice
transcription requires the ingestion transcription settings; the fake transcription path is tested.
