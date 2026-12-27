import io
import json
from collections import Counter
from uuid import uuid4

from glm.db.sql import Connection
from glm.dto import JsonObject, ScheduleSpec, TokenCreate
from glm.joplin.format import Item
from glm.joplin.projection import Graph
from glm.joplin.settings import JoplinSettings
from glm.store import audit, notebook, schedules, tokens
from glm.store import joplin as store

EN = (
    "Choose WebDAV in Joplin synchronization settings. Enter URL, username and password below. "
    "One Joplin profile syncs with exactly one notebook; use a separate "
    "desktop/mobile profile for each notebook. "
    "If this profile previously used WebDAV, back it up and use desktop "
    "'Re-upload local data to sync target' "
    "from ONE device, or use a fresh profile (required for mobile/terminal). "
    "Sync that device first, "
    "then connect other devices using fresh profiles. Keep encryption off for "
    "this target to make notes searchable. "
    "Notebook notes arrive on the next full sync (normally every five minutes; "
    "run 'joplin sync' in terminal)."
)
ZH = (
    "在 Joplin 同步設定選擇 WebDAV，輸入下方網址、使用者名稱和密碼。"
    "一個 Joplin 設定檔只能同步一本筆記本；多本筆記本請在桌面或手機建立各自的設定檔。"
    "如果這個設定檔曾使用 WebDAV，請先備份，再僅從一台桌面裝置執行「重新上傳本機資料至同步目標」，"
    "或使用新的設定檔（手機與終端機須使用新設定檔）。先完成該裝置的同步，再以新設定檔連接其他裝置。"
    "請關閉此目標的端對端加密，筆記本才能讀取及搜尋筆記。筆記本產生的筆記會在下次完整同步時出現，"
    "通常每五分鐘一次；終端機請執行 joplin sync。"
)


def url(base: str, slug: str, generation: str | None) -> str:
    return base.rstrip("/") + f"/dav/{slug}/" + (f"@{generation}/" if generation else "")


async def enable(conn: Connection, slug: str, base: str) -> JsonObject:
    value = await store.state(conn, lock=True)
    if await store.get_bytes(conn, "info.json") is None:
        info = {
            "version": 3,
            "e2ee": {"value": False, "updatedTime": 0},
            "activeMasterKeyId": {"value": "", "updatedTime": 0},
            "masterKeys": [],
            "noteLockKey": None,
            "syncMigrationId": "",
            "ppk": {"value": None, "updatedTime": 0},
            "appMinVersion": "0.0.0",
            "revisionServiceEnabled": {"value": True, "updatedTime": 0},
            "revisionServiceTtlDays": {"value": 90, "updatedTime": 0},
        }
        await store.put(
            conn,
            "info.json",
            io.BytesIO(json.dumps(info, indent="\t").encode()),
            "joplin:enable",
            internal=True,
        )
    issued = await tokens.create(
        conn, TokenCreate(name="joplin-" + uuid4().hex[:12], scopes=["joplin"])
    )
    await store.set_enabled(conn, True)
    await schedules.upsert(
        conn,
        "joplin.scan",
        "joplin.scan",
        ScheduleSpec(interval_seconds=JoplinSettings().joplin_scan_seconds),
    )
    await audit.append(conn, "joplin:management", "joplin.enable", target_id=issued.record.id)
    return {
        "url": url(base, slug, value["generation"]),
        "username": issued.record.name,
        "password": issued.token,
        "instructions": {"en": EN, "zh-TW": ZH},
    }


async def disable(conn: Connection) -> JsonObject:
    await store.state(conn, lock=True)
    await store.set_enabled(conn, False)
    await store.revoke_tokens(conn)
    await audit.append(conn, "joplin:management", "joplin.disable")
    return {"enabled": False}


async def status(conn: Connection, slug: str, base: str) -> JsonObject:
    value = await store.state(conn)
    entries = await store.status_catalog(conn)
    graph = Graph(entries)
    nb = await notebook.get(conn)
    excluded = nb.settings.get("joplin_excluded_folders", []) if nb else []
    e2ee = await store.encrypted_target(conn)
    note_counts = Counter(
        r["item_data"]["props"].get("parent_id")
        for r in entries
        if r["item_type"] == 1 and not r["deleted"]
    )
    encrypted_count = sum(
        1
        for r in entries
        if not r["deleted"]
        and (Item(**r["item_data"]).unreadable or (e2ee and r["origin"] == "sync"))
    )
    folders = []
    for row in entries:
        item = Item(**row["item_data"])
        if item.type != 2 or row["deleted"]:
            continue
        path, _ = graph.folder(item.id)
        count = note_counts[item.id]
        folders.append(
            {
                "id": item.id,
                "path": path,
                "note_count": count,
                "excluded": any(path == p or path.startswith(p + "/") for p in excluded),
                "looks_like_welcome": item.title.casefold().strip("!！ ")
                in {"welcome", "歡迎", "歡迎使用 joplin"},
            }
        )
    counts = await store.counts(conn)
    return {
        "enabled": bool(value["enabled"]),
        "url": url(base, slug, value["generation"]),
        **counts,
        "e2ee": e2ee,
        "encrypted_unindexable_count": encrypted_count,
        "encryption_explanation": {
            "en": "The notebook can only read notes when Joplin encryption is off for this target.",
            "zh-TW": "請關閉此目標的 Joplin 加密，筆記本才能讀取筆記。",
        },
        "last_client_activity": value["last_activity"],
        "user_agent": value["user_agent"],
        "folders": folders,
        "excluded_folders": excluded,
        "writeback": {
            "last_scan": value["last_scan"],
            "pending": len(await store.publish_candidates(conn, 10000)),
            "paused_for_encryption": e2ee,
        },
    }
