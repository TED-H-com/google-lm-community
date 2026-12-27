# Enable a messaging account / 啟用訊息帳號

Prepare the installed API and worker first. Merge only the selected account's
`.toml` example into `~/.config/google-lm/channels.toml`; preserve existing accounts.
Add its credentials from `service.env.example` to the existing private
`~/.config/google-lm/service.env`, preserving other settings. Set both files to 0600.
Use real webhook URLs in place of example.invalid. LINE requires enabling the
HTTPS webhook in its provider console. Telegram polling and Discord gateway
need no public endpoint. These templates contain no usable credentials.
Discord gateway accounts require the installer's `discord` extra. Include it
when preparing the release and retain any other installed extras. The activation
command checks this dependency before creating a binding or restarting services.

After those files and the platform account are ready, run one command as the
same OS user who installed google-lm:

```sh
./deploy/channels/activate.sh telegram lab CHAT_ID
```

Replace `telegram` with `discord`, `line`, or `webhook`, and supply the actual
notebook and chat ID. The command checks the account without receiving updates,
binds only that chat as a reader, and enables a persistent systemd user runner
for polling or gateway accounts. It restarts the managed `google-lm` user service
to reload environment secrets, briefly interrupting API requests. Inbound webhooks
use that API. Other service names and split/foreground layouts use the steps in
[CHANNELS.md](../../docs/CHANNELS.md).
It sends no test message. A running runner is not proof of message delivery;
perform the explicit platform test in [CHANNELS.md](../../docs/CHANNELS.md).
Keep the API and worker running. Services start after reboot only when user
lingering is already enabled.
To grant writing deliberately, use `glm channel bind` with `--role writer`.

先把選定平台的TOML範例合併到既有`channels.toml`，並把所需憑證放進既有
`service.env`，保留其他設定並設為0600；替換範例網址，完成平台端HTTPS設定。
Discord gateway 另需安裝 `discord` 選用套件，準備版本時須一併保留既有選用套件；
啟用指令會先檢查套件，再建立綁定或重啟服務。
接著以安裝google-lm的使用者執行上述一行指令，填入帳號、筆記本與聊天室ID。
預設只授予閱讀權限，並重啟`google-lm`使用者服務以載入憑證（API會短暫中斷）。
Telegram與Discord會建立可隨登入啟動的使用者服務；
LINE與泛用webhook由既有API接收。沒有憑證時不要執行，尚未啟用不代表外部平台已驗收。

Pause a polling/gateway runner with
`systemctl --user disable --now google-lm-channel@telegram.service`.
This preserves the notebook binding; use `glm channel unbind` to revoke access.
