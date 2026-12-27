"""User-visible channel copy, English and Taiwan Traditional Chinese."""

COPY = {
    "command_busy": (
        "Too many pairing or switch commands. Please try again in a minute.",
        "配對或切換指令過於頻繁，請一分鐘後再試。",
    ),
    "pair": (
        "Ask the notebook owner for a pairing code, then send /pair CODE.",
        "請向筆記本擁有者取得配對碼，再傳送 /pair 配對碼。",
    ),
    "paired": (
        "Paired with {slug}. Send a question, or /help.",
        "已配對 {slug}。請傳送問題，或輸入 /help。",
    ),
    "invalid_pair": (
        "That pairing code is invalid, expired, or already used.",
        "配對碼無效、已過期或已使用。",
    ),
    "pair_unavailable": (
        "Could not check that pairing code right now because a notebook is unavailable. "
        "Please try again.",
        "目前有筆記本無法連線，無法驗證配對碼，請稍後再試。",
    ),
    "help": (
        "Ask a question, or forward a URL/file (writers). Commands:\n"
        "/notebooks · /use SLUG · /new · /stop · /sources · /note TEXT\n"
        "/model [PROFILE] · /digest · /status · /unbind · /language en|zh-Hant",
        "傳送問題，或轉傳網址／檔案（需寫入權限）。指令：\n"
        "/notebooks · /use 筆記本 · /new · /stop · /sources · /note 內容\n"
        "/model [設定名稱] · /digest · /status · /unbind · /language en|zh-Hant",
    ),
    "writer": (
        "This chat has read access. Ask the owner for writer access to add sources.",
        "這個聊天室只有讀取權限。新增來源需要擁有者授予寫入權限。",
    ),
    "new": ("New conversation. What would you like to ask?", "已開始新對話。想問什麼？"),
    "stop": ("Stopped the current answer.", "已停止目前的回答。"),
    "thinking": ("Reading your sources…", "正在閱讀來源…"),
    "searching": ("Searching the notebook…", "正在搜尋筆記本…"),
    "writing": ("Writing…", "正在撰寫回答…"),
    "captured": (
        "Saved {count} source(s). I will report when processing finishes.",
        "已儲存 {count} 個來源。處理完成後會通知你。",
    ),
    "ready": ("Source ready: {title}", "來源已就緒：{title}"),
    "failed_source": (
        "Source processing failed: {title}. Check Activity in the web app.",
        "來源處理失敗：{title}。請到網頁的活動紀錄查看。",
    ),
    "deleted_source": (
        "Source removed before processing finished: {title}.",
        "來源在處理完成前已被移除：{title}。",
    ),
    "timeout_source": (
        "Source is taking too long to process: {title}. Check Activity in the web app.",
        "來源處理逾時：{title}。請到網頁的活動紀錄查看。",
    ),
    "oversize": (
        "This file is too large for this bot. Upload it in the web app instead.",
        "檔案超過機器人的大小限制，請改用網頁上傳。",
    ),
    "error": (
        "This request could not be completed. Please try again or check Activity.",
        "無法完成這個請求。請再試一次，或查看活動紀錄。",
    ),
    "unavailable": (
        "That notebook is not available right now. This message was not accepted. "
        "Please send it again later.",
        "這本筆記本目前無法連線，這則訊息尚未受理，請稍後重新傳送。",
    ),
    "notebook_unavailable": ("A notebook is unavailable.", "有筆記本無法連線。"),
    "unavailable_switch": (
        "That notebook is not available right now. This message was not accepted. "
        "You can switch with: {commands}",
        "這本筆記本目前無法連線，這則訊息尚未受理。可切換至：{commands}",
    ),
    "retrying": (
        "The notebook is slow or unavailable. This message has no confirmed outcome yet. "
        "If no reply arrives within a few minutes, send it again.",
        "筆記本回應較慢或暫時無法連線，這則訊息的處理結果尚未確認。若幾分鐘後仍未收到回覆，請重新傳送。",
    ),
    "retry_webhook": (
        "This delivery is not acknowledged; some messages may already have an outcome. "
        "Retry the same events with the same message ids to check or complete delivery.",
        "本次傳送尚未確認，部分訊息可能已有處理結果。"
        "請以相同訊息 id 重送相同事件，以確認或完成傳送。",
    ),
    "interrupted": (
        "This answer was interrupted before it could finish.",
        "這個回答在完成前中斷了。",
    ),
    "unbound": ("This chat is no longer paired with {slug}.", "這個聊天室已解除與 {slug} 的配對。"),
    "binding_inactive": ("Channel binding is no longer active.", "此聊天室的綁定已解除。"),
    "empty_sources": ("No sources yet.", "還沒有來源。"),
    "no_digest": (
        "No digest has been delivered for this notebook yet.",
        "這本筆記本還沒有寄送過摘要。",
    ),
    "use": ("Current notebook: {slug}", "目前的筆記本：{slug}"),
    "busy": (
        "Finish or /stop queued questions before switching notebooks.",
        "請等待問題處理完成，或輸入 /stop，再切換筆記本。",
    ),
    "language": ("Language set to English.", "已切換為繁體中文。"),
    "model": ("Model: {model}", "模型：{model}"),
    "status": (
        "Notebook: {slug}\nRole: {role}\nChannel: {channel}",
        "筆記本：{slug}\n權限：{role}\n頻道：{channel}",
    ),
    "suggest": (
        "Choose a numbered suggestion from the previous answer.",
        "請選擇上一則回答的建議編號。",
    ),
}
ALIASES = {
    "說明": "help",
    "配對": "pair",
    "筆記本": "notebooks",
    "切換": "use",
    "新對話": "new",
    "停止": "stop",
    "來源": "sources",
    "筆記": "note",
    "模型": "model",
    "摘要": "digest",
    "狀態": "status",
    "解除配對": "unbind",
    "語言": "language",
}


def say(key: str, language: str, **values: object) -> str:
    return COPY[key][language == "zh-Hant"].format(**values)


def command(text: str) -> tuple[str, str]:
    if not text.startswith("/"):
        return "", text
    head, _, tail = text.partition(" ")
    name = head[1:].split("@")[0].lower()
    return ALIASES.get(name, name), tail.strip()
