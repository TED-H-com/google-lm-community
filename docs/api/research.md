# Cross-notebook research

All paths below are relative to `/api/v1`. Apply migration `022_research.sql`
using `glm db migrate`. See [history and authority](../adr/0001-research-history.md).

In **Ask across notebooks** on the notebook list, select notebooks to search.
**Don’t save** keeps the conversation only on the current screen. Choosing a
storage notebook lets the owner reopen the conversation from **Saved research**
in that notebook. Click a citation to compare its quote with the cited version. Changing the
storage notebook starts a new conversation and keeps the search selection.
It does not copy earlier messages into the new notebook.

在筆記本清單選取「跨筆記本提問」，勾選要搜尋的筆記本，再指定對話儲存位置。
選「不儲存」時，離開頁面就會失去對話。只有擁有者可以開啟已儲存的研究對話。
即使清除來源，回答時的引文仍會保留。若要移除引文，請刪除對應的回答或整段對話。
點選引文會重新核對來源版本。後續提問一律重新搜尋來源。
變更儲存位置會開啟新對話並保留搜尋範圍，不會複製先前的訊息。

## Stateless answer

`POST /ask` accepts the owner (including an owner browser session) or a
standard bearer with read access. The request below returns a single assistant
[Message](answers.md). Omit `stream` for SSE.

```json
{
  "question": "比較兩份電池報告的 storage capacity",
  "notebooks": ["energy", "field"],
  "history": [],
  "k": 12,
  "include_curated": true,
  "include_derived": false,
  "stream": false
}
```

- `question` is required, nonblank and at most 16,000 characters. Optional
  `history` accepts up to 20 user or assistant turns with `role` and `content`
  (1–16,000 characters per turn). Only text within the history token budget
  enters the prompt. `model` selects a configured profile. Default profiles come
  from the service, independent of which notebooks are searched.
- The **selection** consists of optional `notebooks` (1–64 unique slugs),
  `scope` (`default` or `all`), `k` (1–100, default 12), `include_curated`
  (default true) and `include_derived` (default false). Explicit names take
  precedence. Without names, default scope skips entries marked
  `federation = "on_request"` in their `[databases.<slug>]` settings.
  If every readable notebook is on request, default scope returns 422 before
  planning. Select notebooks explicitly or use `scope: "all"`.
- Unreadable grants supply no passages or notebook status. No readable
  selection returns 403. Publisher credentials cannot ask. As with search,
  a standard token may receive deferred last-used telemetry. No thread,
  message, citation, trace or answer audit row is written by this operation.
- SSE uses `message.started`, `progress`, `retrieval`, `delta`, then
  `message.completed` with `data.message` or `error`. Close the stream to stop.
  A single bilingual plan, verification of grants and federated search share
  a 30-second budget. Waiting for a generation slot and opening the conversation
  pause this clock. Planning reserves time for search with the original question
  if the planner times out. Search uses the existing local ranking and notebook RRF.
  The writer uses the same answer concurrency, input limits and deadline as chat.
  An empty context yields an evidence gap without a writer call.
- `retrieval` and completed messages include `queries` and `coverage` with
  `fusion`, `notebooks`, `partial` and `unchecked`. A timeout, unavailable
  notebook or unchecked selection causes a warning. A deliberate skip alone
  does not. Successful retrieval counts describe matches before context packing.
  `evidence` and `support` retain their chat meaning.
- Citations add `notebook` and `notebook_id`. Use
  `GET /notebooks/{slug}/sources/{source_id}/content?version=V&start=A&end=B&expected_notebook_id=ID`
  with fresh read authority to resolve the half-open range. A mismatched identity
  returns 409 `notebook_identity_mismatch`. Treat a missing or mismatched live
  passage as unavailable. The saved quote and approval record describe answer time.

## Stored conversations

Use `/notebooks/{storage}/research/threads` as the base. Every method requires
the owner, even when the caller holds all notebook token scopes. Browser writes
require `X-GLM-Request: 1`. The storage notebook need not be a search target.

| Method | Relative path | Purpose |
|---|---|---|
| POST | base | Create with `{"title":"Energy","selection":{"notebooks":["energy","field"]}}` (201). Selection is optional. |
| GET | base | List by recent activity. |
| GET | `/{id}` | Read title, default selection and counts. |
| PATCH | `/{id}` | Rename with `{"title":"Energy review"}`. |
| GET | `/{id}/messages` | Read history in order, including snapshots. |
| POST | `/{id}/messages` | Ask with `{"content":"What changed?"}`. Optional `selection` replaces the defaults for this turn. `model` and `stream` work as above. |
| DELETE | `/{id}/messages/{message}` | Delete one message including its quotes. |
| GET | `/{id}/export` | Download Markdown with historical quotes. |
| DELETE | `/{id}` | Delete the entire conversation including all snapshots. |

Lists take `limit` (1–200) and `cursor`, returning `items` and `next_cursor`.
A concurrent send or deletion during generation can return 409 `thread_busy`.
A writer that loses its lease returns 409 `interrupted`. If a race occurs
after SSE headers, inspect the terminal `error` frame for the same status.
Disconnecting during generation, including with `stream=false`, stops the
answer and closes the stored placeholder as `cancelled`. After a crash, a
lease that expires before completion becomes `failed` with code `interrupted`
on recovery or the next history read. Restores interrupt pending answers immediately.

## CLI and MCP

```sh
glm research ask "Compare the measurements" -n energy -n field
glm research ask "Compare the measurements" -n energy -n field --store reviews --json
glm research list reviews
glm research ask "那它的容量呢？" --store reviews --thread THREAD_ID
```

The global MCP tool `ask_notebooks` takes the stateless fields except `history`
and `stream`. It returns text with qualified citations and coverage, plus the
assistant message in structured content. It never opens owner conversations.
