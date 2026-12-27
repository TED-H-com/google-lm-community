# Roadmap and known limits

[繁體中文](ROADMAP.zh-TW.md) · [Release notes](../CHANGELOG.md) · [Delivery plan](PLAN.md)

## Delivered in 1.1.0

- [Cross-notebook research](api/research.md) checks access per notebook and reports incomplete coverage. The owner can keep a conversation and its quoted evidence in a chosen notebook. Changing where to save starts a new conversation.
- [Studio](STUDIO.md) extracts a table from original sources in one notebook with up to 12 user-defined columns. Check the field assignments and any blanks against the sources.
- [Job history cleanup](JOB_RETENTION.md) is optional. Preview the eligible batch and verify a backup before enabling deletion.

## Not built

- **Content hashes in publish status.** If a publish response is lost, a publisher can look up the receipt, version and state. The [status response](api/publish.md) has no content hash to confirm which draft landed. Adding one requires agreement between the publisher and the server.

## Known limits of what is built

- **Research privacy.** A notebook token cannot open owner history. [Saved quotes](adr/0001-research-history.md) remain after source deletion. Remove the corresponding answers or conversations separately. Archives without credentials still include the quotes.
- **Comparing search results.** Federated search combines ranks within each notebook using `1 / (60 + local_rank)`. No study has calibrated these scores across notebooks.
- **Channel outages.** If a chat selected its notebook less than 24 hours ago and any notebook fails to answer the routing check, the service declines new messages with no platform timestamp. This includes Telegram callback queries and generic webhooks that omit the time. Retry once the notebooks respond. [Pairing, selection commands and existing receipts have separate rules.](api/channels.md)
- **Connection pool at capacity.** When every session in a notebook’s pool is in use, a migration or initialization request waits for two connection timeouts if readiness is uncached, or one if it is cached, before returning HTTP 503 `database_error`. With a 1 s timeout, the measured waits were 2.0 s and 1.0 s respectively.
- **Database outages and token checks.** Some routes acquire a database connection before verifying the notebook token. If the cache still shows the database as ready but the Oracle driver fails to connect, even an invalid token gets HTTP 503 `database_error`. The response gives the kind of failure, the error class and the ORA number if available. It never includes the driver’s message, host or schema. Once the database responds, the same invalid token gets HTTP 401.
- **Paired chats after an interrupted restore.** If a restore stops while loading tables, `glm archive restore-clear` refuses to reopen the notebook. Reopening it with incomplete chat bindings or receipts could cause the service to treat a chat as unpaired in that notebook or accept the same event again on redelivery. Run `glm archive import` again with the same archive. It replaces the tables and loads them from the start.
- **Old restore errors.** `glm archive status` can display the original error text from a restore marker written by a build from before November 2026. Review it before sharing command output.
- **Bilingual retrieval planning (Preview, off by default).** In the [32-question trial](EVALUATION.md#preview-bilingual-retrieval-planning), the Preview's first-turn translation-only option increased the number of questions for which the writer received every reference passage. For English questions on Traditional Chinese sources, the count rose from 0 of 16 to 12 of 16. In the reverse direction, it rose from 7 of 16 to 14 of 16. Four of the six misses had passed the translation checks. The trial measured passage selection only.
- **Retrieval evaluation.** The [ONNX retrieval benchmark](EVALUATION.md) missed its recall thresholds in a hosted CI run and met them on the reference machine.
