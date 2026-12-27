# Job history retention / 工作紀錄保留

`glm jobs NOTEBOOK` lists the newest jobs first. Add `--oldest` for the previous
order. The HTTP list API keeps its ascending cursor order.

Cleanup is **off by default**. Migration 095 only adds an index. Replace
`NOTEBOOK` with the notebook slug and [verify a backup](BACKUP.md) first.

| Command | Effect |
|---|---|
| `glm maintenance jobs NOTEBOOK` | Preview one batch without changing the notebook. |
| `glm maintenance jobs NOTEBOOK --apply` | Delete one eligible batch now. |
| `glm maintenance jobs NOTEBOOK --enable` | Schedule hourly cleanup without immediate deletion. |
| `glm maintenance jobs NOTEBOOK --apply --enable` | Delete one batch now and schedule hourly cleanup. |
| `glm maintenance jobs NOTEBOOK --disable` | Disable the schedule without scanning or deleting rows. |

Each pass deletes up to **50 rows**. By default, successful jobs become eligible
after 30 days and failed jobs after 90 days. To change the thresholds, supply
`--success-days` and `--failed-days` on both the preview and the command that
applies or schedules the policy. Large backlogs take multiple passes.

Cleanup preserves referenced jobs, ingestion fences, active leases, cancelled
work and recovery checkpoints. Conservative JSON matching can keep extra rows.
If the scan finds over 100,000 distinct possible reference IDs, cleanup stops
before deleting anything. Deletions and policy changes are audited. Sources,
conversations, audit records and backup files are outside this policy.

## 操作方式

`glm jobs NOTEBOOK` 預設從最新的工作列起，加上 `--oldest` 可沿用舊順序。
HTTP 清單 API 的游標仍按升冪排列。

清理功能**預設關閉**。遷移 095 只會新增索引。請將 `NOTEBOOK` 換成筆記本代稱，
先[備份並驗證](BACKUP.zh-TW.md)，再用 `glm maintenance jobs NOTEBOOK` 預覽一批紀錄。
加上 `--apply` 會立即刪除一批，`--enable` 會排定每小時清理一次，兩者可合併使用。
`--disable` 只停用排程，不掃描或刪除紀錄。

每次最多清理 **50 筆**，預設只清理超過 30 天的成功紀錄和超過 90 天的失敗紀錄。
若要變更天數，預覽與實際執行或啟用排程時都要指定 `--success-days` 和 `--failed-days`。
積存紀錄會分批清理。

仍被引用、用於擷取或復原、持有租約或已取消的工作都會保留。系統從寬認定 JSON 內的引用，
可能多保留部分紀錄。若可能受引用的識別碼超過 100,000 個，系統會在刪除前停止清理。
每次刪除或變更政策都會留下稽核紀錄。此政策不影響來源、對話、稽核紀錄或備份檔。
