# 訊息頻道：從聊天應用程式使用筆記本

訊息頻道讓你從 Telegram、LINE、Discord 或自己的機器人向筆記本提問，接收帶引用的回答，
也能收到來源處理結果、摘要與提醒。機器人不開放匿名查詢：每個聊天室都必須先配對。
本功能的驗證使用本機假平台與真正的 Oracle 資料庫，尚未使用真實機器人帳號測試。

已安裝標準 systemd 使用者服務時，可先依
[啟用套件](../deploy/channels/README.md) 放好選定平台的設定、憑證與聊天室 ID，
再以一行指令檢查帳號、綁定唯讀聊天室並啟動 runner；會短暫重啟 google-lm 載入憑證。

## 先準備伺服器

已存在的筆記本要套用 migration（含 `045_channels.sql` 與 `046_channel_selection.sql`）時，執行 `glm db migrate <slug>`。新筆記本才執行 `glm db init <slug> --title "<title>"`。
在變更 schema 時停止應用程式對該筆記本的操作；不要在 worker 執行期間套用 migration。
接著啟動 API 與 worker：

```sh
glm serve
glm worker
```

設定 `GLM_PUBLIC_URL=https://你的主機名稱`，回答就會附上可開啟原始段落的網頁連結。
連結保留來源版本與精確字元範圍；使用者仍必須登入網頁，不會因取得連結就繞過存取權限。
Telegram 長輪詢不需要公開網址。LINE 與 Telegram webhook 模式需要可連到 API 的 HTTPS 網址。
Discord 使用 gateway，不需要公開 webhook。

三個行程都使用相同的資料庫、模型與頻道設定。Always Free 最多 30 個 session；API 與 worker
使用 `GLM_POOL_MAX`（預設 4），獨立頻道程序使用 `GLM_CLIENT_POOL_MAX`（預設 2）。
模型設定使用既有 `models.toml`，不在頻道設定重複儲存模型金鑰。

The API and worker use `GLM_POOL_MAX` (default 4); a standalone channel runner uses
`GLM_CLIENT_POOL_MAX` (default 2). Count all processes against the database's 30-session limit.

## 設定帳號

建立 `~/.config/google-lm/channels.toml`（或設定 `GLM_CHANNELS_FILE`）。設定檔只放帳號與金鑰；
配對、聊天室、對話、訊息去重與傳送紀錄全部儲存在所屬筆記本的 Oracle 資料庫。
帳號名稱只使用英數字、底線及連字號。`env:名稱` 會讀取該環境變數。

以下各段都是獨立範例，只需加入你要使用的平台：

```toml
[accounts.research]
channel = "telegram"
token = "env:TELEGRAM_BOT_TOKEN"
mode = "polling"

[accounts.lab_line]
channel = "line"
token = "env:LINE_CHANNEL_ACCESS_TOKEN"
secret = "env:LINE_CHANNEL_SECRET"
mode = "webhook"

[accounts.lab_discord]
channel = "discord"
token = "env:DISCORD_BOT_TOKEN"
mode = "gateway"

[accounts.automation]
channel = "webhook"
secret = "env:GLM_WEBHOOK_SECRET"
mode = "webhook"
outbound_url = "https://你的自動化服務.example/notifications"
```

Webhook 祕密至少 16 個字元，請使用隨機產生的長祕密。請勿將設定檔或環境變數提交到 Git。
每個帳號可設定 `max_file_bytes`，預設為 20 MiB；一次訊息的附件總量也使用這個限制。
`api_url`、`content_url` 是受信任的伺服器端選項，主要供本機測試或自管代理使用，一般部署不必設定。

檢查設定與帳號：

```sh
glm channel accounts
glm channel check
glm channel check --account research
glm channel check --account research --chat 123456
```

`glm channel check --account <名稱>` 會針對單一帳號驗證憑證，並顯示機器人身分（`bot_id`、`bot_name`）、
目前 webhook 狀態（`webhook`、`webhook_url`）以及啟動 `glm channels run --account <名稱>` 將會變更的項目
（`runner_changes`）。若同時加上已配對的 `--chat <聊天室ID>`（多本筆記本時可加 `--notebook <slug>`），
會直接向該聊天室傳送一則自我測試訊息，並在支援編輯的平台（Telegram、Discord）立即編輯該則訊息，回報
`sent: true` 與 `edited: true`。
檢查只讀取機器人身分與 webhook 狀態；Telegram 不呼叫 `getUpdates`，不會搶走其他行程的更新。
`glm channel check` 與 `glm channels check` 在任一要求檢查的帳號不健康時，以非零狀態結束。
網頁「設定 → 訊息頻道 → 檢查連線」使用相同的檢查。泛用 webhook 沒有共同的健康檢查協定，
其結果僅表示本機設定有效，實際傳送請使用測試通知。

## Telegram

1. 在 Telegram 與官方 BotFather 對話，用 `/newbot` 建立機器人，將取得的 token 放進
   `TELEGRAM_BOT_TOKEN`。
2. 加入上面的 `[accounts.research]` 設定，執行：

   ```sh
   glm channels run --account research
   ```

3. 依下一節建立配對碼，在與機器人的私訊中傳送。群組請先加入機器人，然後用
   `@機器人名稱 /pair 配對碼` 配對整個群組。群組成員都會共享該群組的權限。

程式啟動時會註冊英文與中文的指令選單。群組只處理提及機器人或回覆機器人的訊息，
不會將一般群組對話自動交給模型。只有一個行程可以對同一個 bot 長輪詢。

要使用 webhook，將該帳號改成 `mode="webhook"`，新增 `secret="env:TELEGRAM_WEBHOOK_SECRET"`，
設定 `GLM_PUBLIC_URL`，再執行相同的 `glm channels run --account research` 註冊。
API 路徑為 `/channels/telegram/research`。這個指令註冊完成後即可結束；實際接收由 `glm serve` 負責。
若 webhook 已存在，長輪詢不會自動刪除它；請先在 Telegram Bot API 明確移除既有 webhook，
或維持 webhook 模式。Webhook 群組建議在設定中填入 `bot_id` 與 `bot_name`（不含 `@`）。

## LINE

1. 建立 LINE 官方帳號，在官方帳號管理後台啟用 Messaging API，並在 LINE Developers 後台
   取得 channel secret 與 channel access token。
2. 加入 `[accounts.lab_line]`。將 webhook URL 設為
   `https://你的主機/channels/line/lab_line`，啟用 webhook。
3. 視需要關閉官方帳號的自動回覆，避免與筆記本重複回覆。啟動 `glm serve` 與 `glm worker`。
4. 加入官方帳號好友，傳送配對碼。群組必須允許機器人加入，並提及機器人。

LINE 的簽章會在解析 JSON 前用原始位元組驗證。新鮮的 reply token 優先使用；過期或已用過時
改用 push。長回答會拆成多則訊息，第一則以外使用 push，可能計入平台訊息額度。
事件時間超過一小時的 LINE 訊息會確認收件並略過，不會執行。
LINE 一般訊息不提供客戶端語系，初次預設英文，可用 `/language zh-Hant` 切換。
群組引用訊息若未提供可驗證的 bot 身分，請直接提及機器人。

## Discord

1. 在 Discord 開發者後台建立 Application 與 Bot，將 token 放進 `DISCORD_BOT_TOKEN`。
2. 啟用 Message Content Intent。透過 OAuth2 邀請 bot，加入 `bot` 與 `applications.commands`
   scope，授予需要的檢視頻道、傳送訊息、嵌入連結、讀取訊息歷史等權限；不需要管理員權限。
3. 安裝選用套件並啟動：

   ```sh
   uv --directory server sync --extra discord
   glm channels run --account lab_discord
   ```

4. 用私訊或斜線指令配對。伺服器頻道需提及／回覆機器人，或使用 `/ask` 等斜線指令。

斜線指令在 gateway 就緒時註冊。一般訊息若無語系資訊，使用 `/language` 切換。
所有回答停用 mention ping，模型無法利用 `@everyone` 通知整個伺服器。附件使用平台下載連結，
同樣經過檔案大小限制與 ingestion 工作佇列。

## 配對與權限

```sh
glm channel pair mybook --account research --role writer --ttl 15m
# 將輸出的 /pair ... 完整傳送給機器人。

glm channel bind mybook --account research --chat 123456 --role reader
glm channel bindings mybook
glm channel unbind mybook BINDING_ID
```

配對碼只能用一次，預設 15 分鐘失效。reader 只能提問；writer 也能傳送網址、檔案與筆記。
兩種權限都不能從聊天刪除內容。網頁擁有者可在「設定 → 訊息頻道」建立配對碼、修改權限、
直接綁定已知聊天室 ID、解除綁定或傳送測試通知。筆記本一般權杖不能管理這些權限。

一個聊天帳號可配對多本筆記本，用 `/notebooks` 查看可用筆記本，`/use mybook` 選擇目前使用的那本。
`/notebooks` 只列出確認已與聊天室綁定的筆記本；其他筆記本無法查詢時，僅顯示不具名的提示。
無法連線的回覆也不會顯示尚未確認綁定的筆記本名稱。
每次配對、綁定或切換都會將所選筆記本標記為目前選用，並將該聊天室在其他筆記本的綁定標記為已取消選用（`deselected_at`）；
若切換當下某本已配對筆記本無法連線，所選筆記本會排入 `channel.deselect` 背景工作，待對方恢復後補齊取消選用，不會阻塞健康的筆記本。
查詢若發現多本可連線筆記本同時選用，會選擇最新的一本並取消較舊的選擇。閘道會在記憶體中記住無法送達的取消選用，並在筆記本恢復後於背景或下次查詢時重試；重新啟動會清除這份記憶體。
仍有一項限制：切換時原筆記本無法連線，之後若原筆記本恢復、新筆記本卻無法連線，而閘道尚未看見兩者同時可用（或閘道已重新啟動），訊息可能送往原筆記本，重送的訊息也可能處理兩次。

A notebook with a binding or receipt for this chat counts as missing if it is reachable but
not ready, for example while it needs a migration. The gateway leaves it unchanged.

When a lookup sees multiple selected bindings, the gateway routes to the newest and deselects the older ones. It remembers missed deselections in memory and retries them in the background or on the next lookup; a restart loses that memory. If the previous notebook was unavailable during a switch and later recovers while the new notebook is unavailable, before the gateway has seen both respond (or after a restart), messages can go to the previous notebook and a redelivered message can be processed twice. A notebook counts as not answering after `channel_lookup_timeout` (2 seconds by default, `GLM_CHANNEL_LOOKUP_TIMEOUT`, at most 10): while a notebook accepts connections and sends nothing, each message that takes this shortcut waits that long. The shortcut is also taken when the event has a platform time later than that selection by more than 10 seconds, which covers the difference between the platform clock and the clock that wrote the selection. An event with no platform time, or one within those 10 seconds, does not take the shortcut while the selection is younger than 24 hours. When a notebook is missing, at least one notebook answered, no receipt was found and this shortcut does not apply, a message other than `/pair` or `/use` is declined: the unavailable reply is sent, nothing is written in any notebook, and the missing notebooks are marked unreachable. The reply offers `/use` for notebooks that answered and hold a binding of the chat only when none of those bindings is selected. That decline is acknowledged, as for every other declined message. A notebook that accepts connections and sends nothing is waited out to the end of `channel_database_timeout` before the decline, because the message cannot be placed without it. The delivery stays unacknowledged only when no notebook answered. `/pair` and `/use` are not held while a notebook is missing: the lookup waits at most `channel_lookup_timeout`, returns a receipt when a notebook that answered holds one, marks the missing notebooks unreachable, and lets the command continue. The receipt is written in the notebook the command names, in the transaction that redeems the code or selects the binding, and that flow looks for the receipt there before it acts. A code or a name that belongs to a missing notebook is unavailable, and the code is not used up.
所選綁定與取消其他選擇的背景工作會在同一筆交易中儲存。工作會持續重試，並保留較新的選擇；時間相同時以綁定 ID 決定一致的順序。
路由快取預設保留 300 秒，使用時不延長；每次接收仍會檢查該綁定是否已取消選用。
另一個行程完成取消選用後，下一則訊息就會重新路由；取消選用尚未送達時，上述限制仍然適用。
聊天綁定或收據所在的筆記本若可連線但尚未就緒（例如仍需遷移），查詢時視為沒有回應，閘道不會寫入該筆記本。
即使切換筆記本或解除綁定，重送訊息仍會沿用找到的原收據。若可連線筆記本的目前選擇已超過 24 小時，或事件帶有平台時間且比該選擇晚超過 10 秒，收據查詢可略過失敗或尚未回應的其他筆記本，繼續使用該綁定；這 10 秒涵蓋平台時鐘與寫入選擇時間的時鐘差。筆記本在查詢開始後經過 `channel_lookup_timeout`（預設 2 秒，`GLM_CHANNEL_LOOKUP_TIMEOUT`，最多 10 秒）仍未回應才視為尚未回應，當某本筆記本接受連線卻不傳送任何資料時，走這條捷徑的每則訊息都會等候這段時間。沒有平台時間的事件，或晚於選擇不超過 10 秒的事件，在選擇未滿 24 小時時不走捷徑。若此時仍有筆記本無法查詢、至少有一本已回應、沒有找到收據，而且這不是 `/pair` 或 `/use`，訊息會被拒絕：送出無法連線的回覆、不在任何筆記本寫入，並把沒有回應的筆記本標成無法連線。只有當已回應的筆記本都不持有選用中的綁定時，回覆才為持有綁定的筆記本提供 `/use`。這則拒絕會像其他已拒絕的訊息一樣確認收件。接受連線卻不傳送資料的筆記本會等到 `channel_database_timeout` 才拒絕，因為少了它這則訊息無法歸位。只有完全沒有筆記本回應時，才不確認收件。`/pair` 與 `/use` 不因有筆記本無法查詢而停下：查詢最多等候 `channel_lookup_timeout`，若已回應的筆記本持有收據就交回該收據，把沒有回應的筆記本標成無法連線，然後讓指令繼續。收據寫在指令所指定的筆記本，與兌換配對碼或選用綁定同一筆交易，而且該流程在動作前會先在那本筆記本查收據。屬於沒有回應的筆記本的配對碼或名稱，回答無法連線，配對碼不會被用掉。這裡保守地計算選擇的時間：切回較早建立的綁定時，24 小時重新起算。此規則假設平台最多重送 24 小時；通用 webhook 呼叫端也須在此期限內重試。收據與綁定並行查詢，共用 `GLM_CHANNEL_DATABASE_TIMEOUT` 的一次期限。跨資料庫受理不是原子操作，收據至少保留 24 小時。
查不到可用選擇時，查詢結果快取十秒，但拒絕前仍檢查目前的連線失敗紀錄。收據查詢完成後若部分筆記本無法連線，只有確定尚未寫入的訊息，才能告知「訊息尚未受理」；這種安全拒絕在 HTTP 已交由平台重送後仍可完成。只有收據已提交、平台已接受回覆，或已記錄聊天室無法接收的永久失敗，才確認收件；未符合上述條件時，回覆暫時傳送失敗、全部筆記本無法連線、達到 128 個受理作業上限時，HTTP 回傳 503，Telegram 輪詢保留位置。HTTP 在短期限（`GLM_CHANNEL_LOOKUP_TIMEOUT`，預設 2 秒）內沒有任何筆記本回答本次收據查詢，或已進入受理但尚未完成時，回傳 503；原作業繼續，HTTP 不會取消提交。若本次查詢已有筆記本回答，而且仍在唯讀查詢、指令解析或傳送確定未寫入的拒絕，則可等到原查詢開始後 `GLM_CHANNEL_DATABASE_TIMEOUT + GLM_CHANNEL_LOOKUP_TIMEOUT`（預設 62 秒）。一般收據查詢仍限於前者的 60 秒，額外 2 秒是有界的解析或傳送餘裕；`/pair`、`/use` 的收據掃描仍在短期限結束。每個作業的期限固定，重送不重設，同批事件並行等待，不逐筆累加。開始受理會立即喚醒等待器；短期限已過時，即使健康筆記本的 `/pair` 之後成功，也可能先回傳 503，再於重送確認收據。輪詢等候結果，LINE 須啟用 webhook 重送。

HTTP normally stops waiting after `GLM_CHANNEL_LOOKUP_TIMEOUT` (2 seconds). Only an answer received by this event’s receipt lookup permits more time for read-only lookup, command resolution or a proven no-write decline. Its fixed deadline is the original lookup start plus `GLM_CHANNEL_DATABASE_TIMEOUT + GLM_CHANNEL_LOOKUP_TIMEOUT` (60 + 2 seconds by default); retries do not renew it and batch events wait concurrently. Ordinary receipt scanning still has its original 60-second budget; `/pair` and `/use` end their scan at the short deadline. Entering acceptance ends the extension: a slow or uncertain write returns retryable 503 without cancelling its transaction. Even a healthy `/pair` may therefore finish after HTTP returned 503 and be confirmed on redelivery. A safe decline that finishes within the budget yields 200 for Telegram/LINE or 202 for generic `wait=false`. Client cancellation or network failure can still require redelivery.
Telegram 輪詢依聊天室保留順序；按鈕回呼歸屬於訊息所在的聊天室，無法讀取聊天室的更新各自獨立。更新因暫時錯誤或尚未達三次上限的非預期錯誤而延後時，同批其他聊天室仍在這一輪處理。每輪結束後只等候一次，取指數退避時間與各錯誤 `retry_after` 的最大值，停止訊號可中斷等候。尚未返回結果的受理作業仍會占用輪詢行程，並非並行受理。非預期錯誤達三次或更新格式錯誤時，須先將略過紀錄提交至稽核日誌。

輪詢位置只越過從前往後連續完成的更新；後方已完成的更新以每帳號的行程內集合記住，重送時略過，位置越過後才移除確認收件資料。當前 `getUpdates(limit=100)` 批次在處理中最多保留 100 筆完成結果，首筆未完成時最多 99 筆；另保留最多 100 筆不在當前批次中的完成結果，包括從記憶體重試後完成的更新，避免再次出現時重複回覆或重新累計三次失敗、寫入略過稽核。這些結果在輪詢位置越過其識別碼前不會消耗確認收件資料。集合沒有時間到期限制，與下述 128 筆、300 秒的結果快取不同。批次外的完成結果超過上限時，會移除最早完成的一筆並記錄 DEBUG；平台先前已移除該更新，因此允許放棄這份完成紀錄。Telegram 在一週沒有更新後會隨機選擇下一個識別碼，輪詢位置可能永遠不會越過舊識別碼，因此靠筆數上限確保記憶體有限。若平台仍回傳未完成的首筆、其餘 99 筆都已完成，就無法安全取得更新的訊息；不會為了繼續抓取而略過首筆。帳號狀態日誌顯示 `window_stalled:<更新識別碼>`，每次停滯只記錄一次 WARNING，包含首筆識別碼與已等候秒數。

輪詢會保存每筆已取得但尚未完成更新的內容與重試次數，包括同聊天室中尚未輪到處理的更新。若 Telegram 不再回傳其中一筆（例如已超過約 24 小時的保留期限），就先依首次取得的順序處理記憶體保留的更新，再依 Telegram 回傳的順序處理當前批次；已知較早但尚未完成的同聊天室更新仍會擋住後續更新，其他聊天室照常處理。由於 Telegram 可能重新隨機選擇識別碼，記憶體保留的更新不按識別碼排序。這筆更新不再擋住 Telegram 的輪詢位置。轉入僅限行程內的記憶體時，會記錄一次 WARNING，列出更新識別碼、聊天室識別鍵與已等候秒數，並明示重啟就會遺失；帳號狀態字串中的 `retained=N` 顯示筆數。這份記憶體每帳號最多保留 100 筆，另有當前批次最多 100 筆；超過上限時放棄最早取得的一筆，另以 WARNING 明確記錄遺失的識別碼、聊天室識別鍵與已等候秒數。這不是持久佇列；平台已移除的更新只留在記憶體，重啟後無法再由平台重送，轉入記憶體時的警告會記錄此風險。

重新啟動後已完成更新的集合也會消失，平台仍保留的更新會重送。收據仍在原受理筆記本時，已受理的問題會沿用原工作，成功的 `/pair`、`/use` 在指令額度內也不會重新配對、切換或再次排入回覆。重送的指令若超過聊天室或帳號的掃描額度，每筆會收到一次「請稍候一分鐘再試」通知，但收據、工作與選用狀態不變；額度檢查刻意放在查收據之前，以限制筆記本掃描次數。沒有收據的配對提示、拒絕回覆，以及未提交成功的「結果尚未確認」通知，在一次重送後可能再出現一次；恢復連線後也可能改為受理。若通知前已提交成功，重送時可讀取的收據會防止重複受理。受理期間的等候通知也可能重複；多次重新啟動可再重複，不能保證跨重啟恰好一次。收據保留期限、切換筆記本與出站傳送後尚未寫回紀錄的限制仍適用。

多事件請求須每則都有結果才回傳 2xx；任一則尚待處理或失敗，整批都留待重送。回傳 503 或呼叫端取消後，只有已證明沒有寫入的拒絕可以繼續；可能已提交的受理絕不改為拒絕。LINE 延後拒絕會清除 reply token 並使用 push。已有或稍後完成的結果保留在行程內快取，用來確認一次重送（最多 128 筆、300 秒），逾期、淘汰或重啟後會重新處理。這不是保證平台持續重送的佇列；若幾分鐘仍未收到回覆，請重新傳送。
A deferred no-write decline may finish in the background; a deferred LINE decline uses push without its reply token. A possible commit is never reclassified as a decline. Completed outcomes remain cached until the whole delivery is acknowledged, including mixed LINE batches. The cache is limited to 128 outcomes for 300 seconds; expiry, eviction and restart permit fresh processing.

提交結果不明時僅告知尚未確認，不會拒絕；訊息識別碼在行程內最多保留 128 筆、300 秒，恢復連線後以收據判定。出站呼叫總期限預設為 40 秒；Runtime.close() 含介面卡清理最多等候 5 秒，未完成的工作會取消。背景工作達 128 個時略過等候通知。
Discord 閘道事件無重送機制，確定未受理時才拒絕；Discord HTTP 橋接則適用上述 HTTP 規則。LINE 等候通知使用 push，保留回答的 replyToken。無法讀取綁定語言時，LINE 拒絕回覆（含 `/pair`）採雙語；Discord 除了繁體中文互動事件外也採雙語。即時回覆與佇列回覆使用相同的平台長度限制及分段方式，斜線指令回覆僅以暫時訊息顯示。
`/use` 遇到進行中或排隊中的回答會請你等待；可用 `/stop` 停止目前回答。已接收附件的來源就緒通知與說明文字提問仍在原筆記本完成。

## 日常使用

- 普通文字是問題；回答保留 `[1]` 引用，附上來源、頁碼或章節。證據不足會明確標示。
- 只傳送網址，或轉傳 PDF、照片、語音與其他附件，會建立待處理來源；writer 才能擷取。
- 附件的說明文字會在來源就緒後作為限定該來源的問題。來源失敗會收到通知，不會用失敗內容作答。
- `/note 文字` 新增人寫的原始筆記；模型回答不會被當作原始來源。
- `/new` 開始新對話；`/stop` 停止目前回答，之後排隊的問題仍會處理。
- `/sources` 顯示最近 20 個來源；`/model [名稱]` 查看／切換模型設定。
- `/digest` 顯示最近排入頻道的完整摘要；`/status` 顯示目前筆記本與權限。
- `/help` 顯示說明；`/language en`、`/language zh-Hant` 切換語言；`/unbind` 解除目前筆記本的配對。

解除綁定會取消此聊天室進行中的頻道工作；權限撤銷後 `/unbind` 不會再傳送確認訊息。
回答預覽、傳送及編輯都會在呼叫平台前重新檢查綁定，呼叫期間不會持有資料庫鎖定。
解除綁定時已在傳送途中的訊息仍可能送達。
重新綁定同一聊天室不會恢復解除綁定時已取消的待傳送訊息。

另支援 `/說明`、`/配對`、`/筆記本`、`/切換`、`/新對話`、`/停止`、`/來源`、`/筆記`、
`/模型`、`/摘要`、`/狀態`、`/解除配對`、`/語言`。建議問題可按按鈕，或回覆 `1`、`2`、`3`。

圖片辨識須依 ingestion 文件設定；未設定時照片原檔仍會保留，處理失敗會收到通知。
語音需設定 `GLM_TRANSCRIPTION_BASE_URL` 與 `GLM_TRANSCRIPTION_MODEL`，必要時再設定
`GLM_TRANSCRIPTION_API_KEY`。單純的語音轉文字仍屬原始內容，並記錄 `metadata.extraction`；
模型撰寫的摘要及回答屬衍生內容。

## 自己串接 webhook

先配對或直接綁定 `automation` 帳號，然後以穩定且唯一的訊息 ID 傳送：

```sh
curl -X POST 'https://你的主機/channels/webhook/automation' \
  -H "Authorization: Bearer $GLM_WEBHOOK_SECRET" \
  -H 'Content-Type: application/json' \
  -d '{"id":"msg-001","chat":"my-chat","user":"me","text":"研究結論是什麼？","language":"zh-Hant"}'
```

預設等待完成，回傳 `response.parts`（文字陣列）。超過等待時間回傳 202，使用**相同 ID**重試即可
查詢同一本筆記本內的結果。收件去重依筆記本及保留期限生效；切換筆記本後重送舊 ID，或保留期限過後重送，可能再次提問。要立即回傳，加入 `?wait=false`；要串流，加入
`Accept: text/event-stream`。需要 `glm worker` 執行。
附件格式為 `attachments:[{"id":"file-1","filename":"paper.pdf","media_type":"application/pdf","url":"https://公開網址/paper.pdf"}]`。
完整請求上限 1 MiB，文字 16,000 個 Unicode 字元，聊天室 ID 100 個字元。

也可改用 HMAC：`X-GLM-Timestamp` 是 Unix 秒數，
`X-GLM-Signature` 是 `sha256=` 加上 `HMAC-SHA256(secret, timestamp + "." + 原始body)` 的十六進位值。
時差不得超過五分鐘。`outbound_url` 收到相同簽章格式與 `Idempotency-Key`；請先驗證簽章，
再以 `id` 去重。沒有 `outbound_url` 就只能取回同步／SSE 回答，無法收到主動通知。

## 發出通知與上線檢查

```sh
glm channel notify mybook --kind test --title '測試' --body '筆記本已連接。'
glm channel notify mybook --kind digest --title '今日摘要' --body '研究進度與引用…' --dedupe-key digest:2026-11-10
```

其他功能只需建立 `channel.notify` 工作，不必引用頻道程式碼。
[API 與工作合約](api/channels.md) 說明完整 payload、重試及傳送紀錄。
暫時失敗會依平台要求退避；使用者封鎖機器人時，綁定標記為無法傳送並保留紀錄。
排入工作成功不代表平台已收件，可在活動紀錄與 `channel_deliveries` 檢查。

真正上線前，每個平台各加入一筆上述設定，再執行相應的 `glm channels run --account 名稱`
（LINE／泛用 webhook 則啟動 API）。用 `glm channel check`、配對與測試通知確認真實帳號。
本儲存庫沒有真實平台 token；長輪詢、簽章、傳送、編輯與下載只對本機假平台驗證。
平台可能有額外的帳號權限、訊息配額與 gateway 設定，須以自己的帳號完成這一步。
傳送採有限次重試：若平台已收件而行程在寫回紀錄前中斷，訊息可能重複；Telegram 沒有傳送去重鍵，LINE reply 改用 push 也有不確定結果的空窗。通知與回答都不保證恰好一次。每五分鐘的 `channel.reconcile` 工作會完成已終止工作的收件與傳送紀錄，並清理逾期資料。

## 首次上線檢核表（First-Run Checklist）

### Telegram：首次設定與實測

1. **建立帳號：** 與 `@BotFather` 執行 `/newbot` 取得 Bot Token；若用 webhook 模式，準備一組隨機祕密字串（`>=16` 字元）與公開 HTTPS 網址

2. **設定：** `channel="telegram"`、`token="env:TELEGRAM_BOT_TOKEN"`、`mode="polling"`（或 `mode="webhook"` + `secret="env:TELEGRAM_WEBHOOK_SECRET"` + `GLM_PUBLIC_URL`）

3. **配對與自我測試：** 啟動 `glm serve`、`glm worker`、`glm channels run --account research`；執行 `glm channel check --account research`；建立配對碼 `glm channel pair <slug> --account research --role writer`，在私訊傳送 `/pair <配對碼>`，再執行 `glm channel check --account research --chat <chat_id>` 驗證傳送與編輯

實測項目：

- 提問（確認即時預覽與 `[1]` 引用連結 `/n/<slug>/passage`）

- 轉傳 PDF／語音檔（確認擷取與來源就緒通知）

- 長回答（確認超過 4,096 UTF-16 單位時自動分段且程式碼區塊與表格不截斷）

- 點擊建議問題按鈕（確認按鈕 spinner 立即停止並送出該題）

- 回答串流中傳送 `/stop` 與 `/new`（確認立即停止與開啟新對話）

### LINE：首次設定與實測

1. **建立帳號：** 在 LINE Official Account Manager 建立官方帳號並啟用 Messaging API；在 LINE Developers Console 取得 Channel Secret 與長效 Channel Access Token

2. **設定：** `channel="line"`、`mode="webhook"`、`token="env:LINE_CHANNEL_ACCESS_TOKEN"`、`secret="env:LINE_CHANNEL_SECRET"`；在 LINE Developers 後台將 Webhook URL 設為 `https://<主機>/channels/line/lab_line` 並開啟 Use webhook、關閉自動回覆

3. **配對與自我測試：** 啟動 `glm serve`、`glm worker`；執行 `glm channel check --account lab_line`；加機器人好友並傳送 `/pair <配對碼>`；執行 `glm channel check --account lab_line --chat <userId>`

實測項目：

- 提問（確認 45 秒內使用 `replyToken` 回覆且不夾帶 `X-Line-Retry-Key`）

- 上傳 PDF 或圖片／音訊（確認透過 `api-data.line.me` 下載）

- 長回答（確認超過 5,000 字時第一段後改用 `push` 並附帶 `X-Line-Retry-Key`）

- 點擊底部 Quick Reply 建議按鈕

- 傳送 `/stop` 與 `/new`

### Discord：首次設定與實測

1. **建立帳號：** 在 Discord Developer Portal 建立 Application 與 Bot，取得 Bot Token；在 Bot 頁面開啟 **Message Content Intent**；以 OAuth2 URL Generator 勾選 `bot` 與 `applications.commands` 邀請進伺服器

2. **設定：** `channel="discord"`、`mode="gateway"`、`token="env:DISCORD_BOT_TOKEN"`；安裝 `uv --directory server sync --extra discord`

3. **配對與自我測試：** 啟動 `glm serve`、`glm worker`、`glm channels run --account lab_discord`；執行 `glm channel check --account lab_discord`；在私訊或用 `/pair` 斜線指令配對；執行 `glm channel check --account lab_discord --chat <channel_id>` 驗證傳送與編輯

實測項目：

- 私訊提問與伺服器頻道 `@Bot` 提問、`/ask` 斜線指令

- 附加 PDF 檔案並附上問題說明

- 超過 2,000 字的長回答（確認自動分段與引用 embed）

- 回覆 `1`、`2`、`3` 觸發建議問題

- 回答串流中傳送 `/stop` 與 `/new`

### 泛用 Webhook：首次設定與實測

1. **建立帳號：** 準備你的外部系統或腳本，以及一組長度至少 16 字元的共享祕密（若需接收主動通知，準備 HTTPS `outbound_url`）

2. **設定：** `channel="webhook"`、`mode="webhook"`、`secret="env:GLM_WEBHOOK_SECRET"`、選填 `outbound_url="https://..."`

3. **配對與自我測試：** 啟動 `glm serve`、`glm worker`；執行 `glm channel bind <slug> --account automation --chat my-chat --role writer`

實測項目：

- 以 `Bearer` 或 `X-GLM-Signature` POST 問題（測試同步等待、`?wait=false` 與 `Accept: text/event-stream`）

- 傳送含公開 `url` 的 `attachments` 物件

- 測試長回答分段（`response.parts`）

- 傳送 `/suggest 1`

- 傳送 `/stop` 與 `/new`

## 尚未對真實帳號驗證的平台假設與官方文件對照

本專案的自動化測試透過本機 HTTP／Gateway 模擬器驗證下列協定行為；首次連接真實平台帳號時，請對照以下官方文件確認：

1. **Telegram UTF-16 `MessageEntity` 位移與長度（`offset` / `length`）**
   - **假設與實作：** 不使用 `parse_mode`，改由 AST 計算 `entities`（`bold`、`italic`、`code`、`pre`、`text_link`），且 `offset` 與 `length` 以 UTF-16 code units（`len(s.encode("utf-16-le")) // 2`）計算，使含漢字與 surrogate pair 表情符號（如 `😀𠮷`）的訊息不會錯位；單則訊息上限為 4,096 個 UTF-16 code units。
   - **官方文件：** <https://core.telegram.org/bots/api#messageentity>、<https://core.telegram.org/bots/api#sendmessage>
2. **Telegram `editMessageText`、連結預覽與 `answerCallbackQuery`**
   - **假設與實作：** 串流預覽與最終回答第 1 段透過 `editMessageText` 更新同一則訊息，並傳遞 `link_preview_options={"is_disabled": True}`；若長回答在預覽後拆為多段，第 1 段編輯原預覽訊息、後續段落以 `sendMessage` 補發；若使用者刪除了預覽訊息導致 `editMessageText` 永久失敗（400），自動改用 `sendMessage`；若內容未變更而回傳 `400 Bad Request: message is not modified` 則視為成功。使用者點擊 inline keyboard 按鈕時立即呼叫 `answerCallbackQuery` 停止按鈕讀取動畫，`callback_data` 為 `/suggest <inbox_id> <index>`（上限 64 bytes）。
   - **官方文件：** <https://core.telegram.org/bots/api#editmessagetext>、<https://core.telegram.org/bots/api#answercallbackquery>、<https://core.telegram.org/bots/api#inlinekeyboardbutton>
3. **Telegram Webhook `secret_token` 與檔案下載上限（20 MB）**
   - **假設與實作：** `setWebhook` 設定 `secret_token` 後，Telegram 會在每次呼叫 `/channels/telegram/{account}` 時帶上 `X-Telegram-Bot-Api-Secret-Token` 標頭；標準雲端 Bot API 的 `getFile` 下載上限為 20 MB（`https://api.telegram.org/file/bot<token>/<file_path>`）。
   - **官方文件：** <https://core.telegram.org/bots/api#setwebhook>、<https://core.telegram.org/bots/api#getfile>
4. **LINE `replyToken` 效期、`X-Line-Signature` 與 `X-Line-Retry-Key`**
   - **假設與實作：** Webhook 請求必須先對原始 request body 以 Channel Secret 計算 `Base64(HMAC-SHA256(secret, raw_body))` 並比對 `X-Line-Signature`。`replyToken` 僅能使用一次且於事件發生後約 1 分鐘內失效；程式在事件時間戳 45 秒內對第 1 段回答優先呼叫 `/v2/bot/message/reply`（**不帶** `X-Line-Retry-Key`，因 LINE 官方規格僅在 `push` 等主動端點支援 `X-Line-Retry-Key`，在 `reply` 帶該標頭會回傳 400），若回傳 400 或超過 45 秒及後續分段則改呼 `/v2/bot/message/push` 並附上 UUID 格式的 `X-Line-Retry-Key`（重試已成功請求時 LINE 回傳 `409 Conflict`）。單則文字上限 5,000 字，Quick Reply `label` 上限 20 字。
   - **官方文件：** <https://developers.line.biz/en/reference/messaging-api/#signature-validation>、<https://developers.line.biz/en/reference/messaging-api/#send-reply-message>、<https://developers.line.biz/en/reference/messaging-api/#send-push-message>、<https://developers.line.biz/en/reference/messaging-api/#retry-api-request>
5. **LINE 附件下載端點與提及（Mention）位移**
   - **假設與實作：** 圖片、音訊、影片與檔案透過 `https://api-data.line.me/v2/bot/message/{messageId}/content` 下載；群組訊息的 `mention.mentionees` 以 UTF-16 `index` 與 `length` 標示，`isSelf=true` 代表提及本機器人。
   - **官方文件：** <https://developers.line.biz/en/reference/messaging-api/#get-content>、<https://developers.line.biz/en/reference/messaging-api/#wh-text>
6. **Discord Gateway `MESSAGE_CONTENT` Intent、訊息長度、`allowed_mentions` 與 `nonce`**
   - **假設與實作：** 讀取伺服器一般訊息文字需在 Developer Portal 與程式同時啟用 Privileged Intent `MESSAGE_CONTENT`（斜線指令則透過 `INTERACTION_CREATE` 運作，3 秒內 `defer(ephemeral=True)`、15 分鐘內 `followup.send`）。REST 傳送訊息上限為 `content` 2,000 字元、embed `description` 4,096 字元；每次傳送與編輯皆設定 `allowed_mentions={"parse": [], "replied_user": False}` 防止 `@everyone`／角色／使用者被誤 ping；`POST /channels/{channel.id}/messages` 使用最長 25 字元內的整數串 `nonce` 搭配 `enforce_nonce=True` 去重；附件僅允許自 `https://cdn.discordapp.com` 或 `https://media.discordapp.net` 下載。
   - **官方文件：** <https://discord.com/developers/docs/events/gateway#message-content-intent>、<https://discord.com/developers/docs/resources/message#create-message>、<https://discord.com/developers/docs/resources/message#allowed-mentions-object>、<https://discord.com/developers/docs/interactions/receiving-and-responding>
