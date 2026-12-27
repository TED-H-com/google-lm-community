"""Bounded, read-only diagnostics shared by the CLI and owner API.

Errors are deliberately categorized, never interpolated: driver, TOML and TLS
exceptions can contain passwords, keys, connection strings or wallet contents.
"""

import asyncio
import ipaddress
import os
import shutil
import ssl
import stat
import time
import unicodedata
from collections.abc import Awaitable, Callable
from contextlib import aclosing, suppress
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal

import httpx
from pydantic import BaseModel, Field

from glm.answer.prompt import SYSTEM
from glm.asyncio_tools import cancel_tasks, protected, run_checks
from glm.auth.owner import owner_secret
from glm.browser.settings import BrowserSettings
from glm.channels.settings import accounts as channel_accounts
from glm.config import Settings
from glm.db import lifecycle, migrations, models
from glm.db.registry import DatabaseConfig, DatabaseRegistry
from glm.embed import estimate_tokens
from glm.jobs.registry import discover
from glm.llm import cli
from glm.llm.base import Delta, Final, Options, Turn
from glm.llm.profiles import Profiles
from glm.llm.settings import ModelSettings
from glm.ops import environment
from glm.ops.settings import OpsSettings
from glm.ops.version import identity
from glm.pages.renderer import Renderer
from glm.store import ops

Status = Literal["ok", "warning", "failure"]


def _passphrase_file_problem(path: Path) -> str | None:
    """Why this passphrase file cannot encrypt a backup, without returning its text."""
    from glm.archive.crypto import normalize
    from glm.archive.errors import PassphraseTooShort

    try:
        info = path.stat()
    except FileNotFoundError:
        return "missing"
    except OSError:
        return "unreadable"
    if not stat.S_ISREG(info.st_mode):
        return "missing"
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        return "unreadable"
    line = text.splitlines()[0] if text else ""
    try:
        normalize(line)
    except PassphraseTooShort:
        return "short"
    return None


def _storage_amount(n: int) -> str:
    if n >= 1024**3:
        return f"{n / 1024**3:.1f} GiB"
    if n >= 1024**2:
        return f"{n / 1024**2:.1f} MiB"
    return f"{n} bytes"


def bilingual(en: str, zh: str) -> dict[str, str]:
    return {"en": en, "zh-Hant": zh}


class Check(BaseModel):
    id: str
    status: Status
    notebook: str | None = None
    message: dict[str, str]
    action: dict[str, str] | None = None
    metrics: dict[str, Any] = Field(default_factory=dict)


class CheckSpec(BaseModel):
    id: str
    scope: dict[str, str]
    verifies: dict[str, str]
    fix: dict[str, str]


HOST_SCOPE = bilingual("Host", "主機")
NOTEBOOK_SCOPE = bilingual("Notebook", "筆記本")

CHECK_REGISTRY: tuple[CheckSpec, ...] = (
    CheckSpec(
        id="service.page_renderer",
        scope=HOST_SCOPE,
        verifies=bilingual(
            "The isolated page renderer starts using the same probe as pages/status",
            "使用與 pages/status 相同的探測，確認隔離的頁面轉譯器可啟動",
        ),
        fix=bilingual(
            "Install Node 24 or newer and libseccomp2 (Debian/Ubuntu) or "
            "libseccomp (Fedora); rebuild with make web",
            "安裝 Node 24 以上與 libseccomp2（Debian/Ubuntu）或 "
            "libseccomp（Fedora），再執行 make web",
        ),
    ),
    CheckSpec(
        id="config.directory",
        scope=HOST_SCOPE,
        verifies=bilingual(
            "`~/.config/google-lm` exists, is owned by the current user, and is mode `0700`",
            "`~/.config/google-lm` 存在、為目前使用者所有，且權限為 `0700`",
        ),
        fix=bilingual(
            "Run `chmod 700 ~/.config/google-lm`",
            "執行 `chmod 700 ~/.config/google-lm`",
        ),
    ),
    CheckSpec(
        id="config.databases",
        scope=HOST_SCOPE,
        verifies=bilingual(
            "`databases.toml` exists, is owned by the current user, and is mode `0600`",
            "`databases.toml` 存在、為目前使用者所有，且權限為 `0600`",
        ),
        fix=bilingual(
            (
                "Create `~/.config/google-lm/databases.toml` and run `chmod 600 "
                "~/.config/google-lm/databases.toml`"
            ),
            (
                "建立 `~/.config/google-lm/databases.toml`，並執行 `chmod 600 "
                "~/.config/google-lm/databases.toml`"
            ),
        ),
    ),
    CheckSpec(
        id="config.models",
        scope=HOST_SCOPE,
        verifies=bilingual(
            (
                "When `models.toml` is present, it is owned by the current user and mode "
                "`0600`; when absent, automatic CLI/API model discovery is active"
            ),
            (
                "若 `models.toml` 存在，確認為目前使用者所有且權限為 "
                "`0600`；若未建立，則啟用自動模型偵測"
            ),
        ),
        fix=bilingual(
            (
                "Run `chmod 600 ~/.config/google-lm/models.toml`, or remove an empty "
                "`models.toml` to use discovery (`models.toml.example` holds the template)"
            ),
            (
                "執行 `chmod 600 ~/.config/google-lm/models.toml`，或移除空白的 `models.toml` "
                "以啟用自動偵測（範本位於 `models.toml.example`）"
            ),
        ),
    ),
    CheckSpec(
        id="config.service.env",
        scope=HOST_SCOPE,
        verifies=bilingual(
            "When `service.env` is present, it is owned by the current user and mode `0600`",
            "若 `service.env` 存在，確認為目前使用者所有且權限為 `0600`",
        ),
        fix=bilingual(
            "Run `chmod 600 ~/.config/google-lm/service.env`",
            "執行 `chmod 600 ~/.config/google-lm/service.env`",
        ),
    ),
    CheckSpec(
        id="config.registry",
        scope=HOST_SCOPE,
        verifies=bilingual(
            (
                "`databases.toml` parses cleanly and lists configured notebooks (`warning` "
                "when 0 notebooks are registered)"
            ),
            "`databases.toml` 語法正確並列出已設定的筆記本（尚未設定任何筆記本時為 `warning`）",
        ),
        fix=bilingual(
            (
                'For cloud, run `glm cloud create <slug> --profile <profile> --title "<title>"`. '
                "For local, register the notebook, provide its configured password and export "
                "the admin password, then run `glm db bootstrap <slug> --admin-user SYSTEM "
                "--admin-password-env GLM_ORACLE_PASSWORD` and "
                '`glm db init <slug> --title "<title>"`'
            ),
            (
                '雲端請執行 `glm cloud create <slug> --profile <profile> --title "<title>"`。'
                "本機請先登記筆記本、依設定提供筆記本密碼並匯出管理員密碼，再執行 "
                "`glm db bootstrap <slug> --admin-user SYSTEM --admin-password-env "
                'GLM_ORACLE_PASSWORD` 與 `glm db init <slug> --title "<title>"`'
            ),
        ),
    ),
    CheckSpec(
        id="config.notebook",
        scope=HOST_SCOPE,
        verifies=bilingual(
            (
                "The `--notebook SLUG` requested on "
                "the command line is registered in "
                "`databases.toml`"
            ),
            "命令列指定的 `--notebook SLUG` 已登記於 `databases.toml`",
        ),
        fix=bilingual(
            "Run `glm db list` to inspect registered notebook slugs",
            "執行 `glm db list` 查看已登記的筆記本代稱",
        ),
    ),
    CheckSpec(
        id="config.credentials",
        scope=NOTEBOOK_SCOPE,
        verifies=bilingual(
            (
                "Database password (`password_env` / `password_file`) and optional PEM "
                "wallet (`wallet_dir` mode `0700`, `ewallet.pem` and `tnsnames.ora` mode "
                "`0600`, `wallet_password_env` / `wallet_password_file`) open without "
                "interactive prompting"
            ),
            (
                "資料庫密碼（`password_env`／`password_file"
                "`）與選用的 PEM 錢包（`wallet_dir` 權限 "
                "`0700`、`ewallet.pem` 與 `tnsnames.ora` 權限 "
                "`0600`、`wallet_password_env`／`walle"
                "t_password_file`）可直接開啟而不需互動輸入"
            ),
        ),
        fix=bilingual(
            (
                "Set the password and wallet password variables in `service.env`, ensure "
                "`ewallet.pem` and `tnsnames.ora` are mode `0600` in a `0700` wallet "
                "directory, or run `glm cloud wallet <slug>`"
            ),
            (
                "在 `service.env` 設定密碼與錢包密碼變數，確認 `wallet_dir` 權限為 `0700` 且 "
                "`ewallet.pem`、`tnsnames.ora` 權限為 `0600`，或執行 `glm cloud wallet <slug>`"
            ),
        ),
    ),
    CheckSpec(
        id="database.duplicate",
        scope=NOTEBOOK_SCOPE,
        verifies=bilingual(
            "The notebook ID is not registered under different connection settings",
            "此筆記本 ID 未以不同連線設定重複登記",
        ),
        fix=bilingual(
            "Remove the duplicate notebook entry from databases.toml",
            "請從 databases.toml 移除重複的筆記本設定",
        ),
    ),
    CheckSpec(
        id="database.connection",
        scope=NOTEBOOK_SCOPE,
        verifies=bilingual(
            "Connects in `python-oracledb` thin mode and measures round-trip latency",
            "以 `python-oracledb` thin 模式連線並量測往返延遲",
        ),
        fix=bilingual(
            (
                "Verify `dsn`, `user`, password, and wallet; if a cloud database is stopped, "
                "run `glm cloud start <slug>`"
            ),
            (
                "確認 `dsn`、`user`、密碼與錢包設定；若雲端資料庫已停止，請"
                "執行 `glm cloud start <slug>`"
            ),
        ),
    ),
    CheckSpec(
        id="database.schema",
        scope=NOTEBOOK_SCOPE,
        verifies=bilingual(
            (
                "`schema_migrations` matches the installed code with no pending, unknown, or "
                "modified migrations"
            ),
            "`schema_migrations` 與目前程式版本一致，無待套用、未知或被修改的遷移項目",
        ),
        fix=bilingual(
            (
                "Stop the service, run `glm db migrate <slug>` (or `glm db migrate --all`), "
                "then start the service"
            ),
            "停止服務，執行 `glm db migrate <slug>`（或 `glm db migrate --all`）後再啟動服務",
        ),
    ),
    CheckSpec(
        id="database.privileges",
        scope=NOTEBOOK_SCOPE,
        verifies=bilingual(
            "Application user has required grants (`DB_DEVELOPER_ROLE`, `CTXAPP`)",
            "資料庫帳號具備必要權限（`DB_DEVELOPER_ROLE`、`CTXAPP`）",
        ),
        fix=bilingual(
            (
                "Run `glm db bootstrap <slug> --admin-user SYSTEM --admin-password-env "
                "GLM_ORACLE_PASSWORD` (local; `--admin-user ADMIN` on Autonomous Database) to "
                "grant `DB_DEVELOPER_ROLE` and `CTXAPP`; `glm db check <slug>` only reports "
                "them, to confirm after the grant"
            ),
            (
                "執行 `glm db bootstrap <slug> --admin-user SYSTEM --admin-password-env "
                "GLM_ORACLE_PASSWORD`（本機；Autonomous Database 為 `--admin-user ADMIN`）以授予 "
                "`DB_DEVELOPER_ROLE` 與 `CTXAPP`；`glm db check <slug>` 僅回報權限，用於授權後確認"
            ),
        ),
    ),
    CheckSpec(
        id="database.vector_type",
        scope=NOTEBOOK_SCOPE,
        verifies=bilingual(
            "A vector value can be built in the database",
            "資料庫可建立向量值",
        ),
        fix=bilingual(
            "Use Oracle AI Database 26ai (23.26+) and run `glm db check <slug>`",
            "請使用 Oracle AI Database 26ai（23.26 以上）並執行 `glm db check <slug>`",
        ),
    ),
    CheckSpec(
        id="database.oracle_text",
        scope=NOTEBOOK_SCOPE,
        verifies=bilingual(
            "Oracle Text `WORLD_LEXER` preference (`GLM_LEXER`) is present",
            "Oracle Text `WORLD_LEXER` 斷詞設定（`GLM_LEXER`）已建立",
        ),
        fix=bilingual(
            "Investigate and repair the missing or invalid `GLM_LEXER` preference manually",
            "請人工調查並修復缺少或無效的 `GLM_LEXER` 斷詞設定",
        ),
    ),
    CheckSpec(
        id="database.model_present",
        scope=NOTEBOOK_SCOPE,
        verifies=bilingual(
            (
                "In-database ONNX model (`GLM_MULTILINGUAL_E5_SMALL`) is present by name in "
                "`USER_MINING_MODELS`"
            ),
            (
                "資料庫內 ONNX 嵌入模型（`GLM_MULTILINGUAL_E5_SMALL`）依名稱存在於 "
                "`USER_MINING_MODELS`"
            ),
        ),
        fix=bilingual(
            (
                "Run `glm db reembed <slug> --embedding oracle_onnx` with a worker; only if "
                'that job fails with "No active embedding set", run '
                '`glm db init <slug> --title "<title>"`'
            ),
            (
                "搭配 worker 執行 `glm db reembed <slug> --embedding oracle_onnx`；"
                '僅當該工作因 "No active embedding set" 失敗時，才執行 '
                '`glm db init <slug> --title "<title>"`'
            ),
        ),
    ),
    CheckSpec(
        id="database.job_handlers",
        scope=NOTEBOOK_SCOPE,
        verifies=bilingual(
            (
                "Every queued or scheduled job kind in the database has a registered handler "
                "in this release"
            ),
            "資料庫中所有待處理或排程的工作類型皆有對應的處理器",
        ),
        fix=bilingual(
            "Upgrade to the release that defines the job kind and restart the service",
            "升級至支援該工作類型的版本並重新啟動服務",
        ),
    ),
    CheckSpec(
        id="database.text_index",
        scope=NOTEBOOK_SCOPE,
        verifies=bilingual(
            (
                "Oracle Text index (`CHUNKS_TEXT_IDX`) is valid with 0 pending rows and 0 "
                "`CTX_USER_INDEX_ERRORS`"
            ),
            (
                "Oracle Text "
                "全文索引（`CHUNKS_TEXT_IDX`）狀態有效，且無待同步項目"
                "或 `CTX_USER_INDEX_ERRORS` 錯誤"
            ),
        ),
        fix=bilingual(
            (
                "Inspect `CTX_USER_INDEX_ERRORS` and synchronize `CHUNKS_TEXT_IDX` with "
                "`ctx_ddl.sync_index`"
            ),
            "檢查 `CTX_USER_INDEX_ERRORS`，並以 `ctx_ddl.sync_index` 同步 `CHUNKS_TEXT_IDX`",
        ),
    ),
    CheckSpec(
        id="database.storage",
        scope=NOTEBOOK_SCOPE,
        verifies=bilingual(
            (
                "Used segment storage vs the smaller of the database quota and "
                "`quota_gb` (`warning` at >= 80%; database quota is `unknown` when "
                "it cannot be read)"
            ),
            (
                "已使用儲存空間佔資料庫配額與 `quota_gb` 中較小者的比例"
                "（達 80% 時發出 `warning`；無法讀取資料庫配額時為 `unknown`）"
            ),
        ),
        fix=bilingual(
            (
                "Export backups and remove unneeded sources before the quota fills, or "
                "adjust `quota_gb` in `databases.toml`"
            ),
            "在配額用盡前匯出備份並移除不需要的來源，或調整 `databases.toml` 中的 `quota_gb`",
        ),
    ),
    CheckSpec(
        id="database.pool_budget",
        scope=NOTEBOOK_SCOPE,
        verifies=bilingual(
            (
                "Configured service and client pools plus one diagnostic session stay at or "
                "below 80% of `GLM_SESSION_LIMIT` (default 30)"
            ),
            ("設定的服務與用戶端連線池加一個診斷連線不超過 `GLM_SESSION_LIMIT`（預設 30）的 80%"),
        ),
        fix=bilingual(
            ("Reduce configured pool sizes or process counts in `service.env`"),
            "調低 `service.env` 中設定的連線池大小或行程數",
        ),
    ),
    CheckSpec(
        id="database.sessions",
        scope=NOTEBOOK_SCOPE,
        verifies=bilingual(
            (
                "Active database sessions vs `GLM_SESSION_LIMIT` (`warning` at >= 80% or "
                "when session view is unavailable)"
            ),
            "目前資料庫連線數佔 `GLM_SESSION_LIMIT` 比例（達 80% 或無法查詢時發出 `warning`）",
        ),
        fix=bilingual(
            "Close unused client connections or lower `GLM_POOL_MAX`",
            "關閉未使用的外部連線，或調低 `GLM_POOL_MAX`",
        ),
    ),
    CheckSpec(
        id="database.inactivity",
        scope=NOTEBOOK_SCOPE,
        verifies=bilingual(
            "Estimates the 7-day Always Free inactivity window reset by this connection",
            "估算本次連線重置後的 Always Free 7 天閒置停止期限",
        ),
        fix=bilingual(
            (
                "Informational (`ok`); keep the service running or run `glm cloud start "
                "<slug>` if stopped after 7 idle days"
            ),
            (
                "資訊提示（`ok`）；保持服務執行，若閒置滿 7 天自動停止可執行 "
                "`glm cloud start <slug>`"
            ),
        ),
    ),
    CheckSpec(
        id="work.worker",
        scope=NOTEBOOK_SCOPE,
        verifies=bilingual(
            ("Worker heartbeat (`ops_worker.seen_at`) recorded within the last 3 minutes (180 s)"),
            "最近 3 分鐘（180 秒）內有背景工作程序心跳紀錄（`ops_worker.seen_at`）",
        ),
        fix=bilingual(
            (
                "Start or restart the service (`glm up` or `glm service restart`) and "
                "inspect `glm service logs`"
            ),
            "啟動或重啟服務（`glm up` 或 `glm service restart`），並查看 `glm service logs`",
        ),
    ),
    CheckSpec(
        id="work.waiting",
        scope=NOTEBOOK_SCOPE,
        verifies=bilingual(
            "Queued jobs waiting (`warning` when the oldest waiting job exceeds 300 s)",
            "佇列中待處理的工作（最久待處理工作超過 300 秒時發出 `warning`）",
        ),
        fix=bilingual(
            "Check worker logs and database connectivity",
            "檢查背景工作程序紀錄與資料庫連線",
        ),
    ),
    CheckSpec(
        id="work.expired",
        scope=NOTEBOOK_SCOPE,
        verifies=bilingual(
            "No running jobs have expired leases (`lease_until` in the past)",
            "無執行中工作的租約過期（`lease_until` 早於目前時間）",
        ),
        fix=bilingual(
            "Ensure `glm up` or `glm worker` is running so expired leases are recovered",
            "確認 `glm up` 或 `glm worker` 正在執行，以回收過期租約",
        ),
    ),
    CheckSpec(
        id="work.overdue",
        scope=NOTEBOOK_SCOPE,
        verifies=bilingual(
            "No enabled schedules are overdue by more than 5 minutes",
            "無已啟用的排程延遲超過 5 分鐘",
        ),
        fix=bilingual(
            "Ensure the worker is running and inspect schedule handlers in `glm service logs`",
            "確認背景工作程序正在執行，並於 `glm service logs` 檢查排程處理器",
        ),
    ),
    CheckSpec(
        id="work.streaming",
        scope=NOTEBOOK_SCOPE,
        verifies=bilingual(
            "No answers have been stuck in `streaming` state for over 10 minutes",
            "無回答卡在 `streaming` 狀態超過 10 分鐘",
        ),
        fix=bilingual(
            "Inspect API logs and cancel the affected answer before retrying",
            "查看 API 紀錄，取消受影響的回答後再重試",
        ),
    ),
    CheckSpec(
        id="work.failed",
        scope=NOTEBOOK_SCOPE,
        verifies=bilingual(
            "No jobs failed in the last 24 hours",
            "過去 24 小時內無失敗工作",
        ),
        fix=bilingual(
            "Inspect failed jobs in **Activity** and fix the underlying cause before retrying",
            "在網頁介面「工作紀錄」查看失敗工作，排除原因後再重試",
        ),
    ),
    CheckSpec(
        id="channels.bindings",
        scope=NOTEBOOK_SCOPE,
        verifies=bilingual(
            (
                "Every active chat binding in `channel_bindings` refers to an account "
                "configured in `channels.toml` on this host"
            ),
            (
                "`channel_bindings` 中所有啟用中的聊天綁定皆對應此主機 `channels.toml` "
                "已設定的通道帳號"
            ),
        ),
        fix=bilingual(
            (
                "Configure the missing account under `[accounts.<name>]` in "
                "`~/.config/google-lm/channels.toml`, or remove the binding with "
                "`glm channel unbind <slug> <binding-id>`"
            ),
            (
                "在 `~/.config/google-lm/channels.toml` 的 `[accounts.<name>]` 設定缺少的帳號，"
                "或執行 `glm channel unbind <slug> <binding-id>` 移除綁定"
            ),
        ),
    ),
    CheckSpec(
        id="service.clock",
        scope=NOTEBOOK_SCOPE,
        verifies=bilingual(
            "Host UTC clock and Oracle `SYSTIMESTAMP` differ by at most 300 s",
            "主機 UTC 時間與 Oracle `SYSTIMESTAMP` 時鐘差不超過 300 秒",
        ),
        fix=bilingual(
            "Enable NTP time synchronization on the host (`sudo timedatectl set-ntp true`)",
            "啟用主機 NTP 時間同步（`sudo timedatectl set-ntp true`）",
        ),
    ),
    CheckSpec(
        id="service.clock_local",
        scope=HOST_SCOPE,
        verifies=bilingual(
            "Host UTC clock has a plausible year (>= 2026)",
            "主機 UTC 日期合理（年份 >= 2026）",
        ),
        fix=bilingual(
            "Enable system clock synchronization",
            "啟用系統時間同步",
        ),
    ),
    CheckSpec(
        id="service.public_url",
        scope=HOST_SCOPE,
        verifies=bilingual(
            "`GLM_PUBLIC_URL` is configured whenever `GLM_HOST` is not a loopback address",
            "當 `GLM_HOST` 非迴路位址時，已設定 `GLM_PUBLIC_URL`",
        ),
        fix=bilingual(
            "Set `GLM_PUBLIC_URL` to the external HTTPS origin in `service.env`",
            "在 `service.env` 將 `GLM_PUBLIC_URL` 設為對外的 HTTPS 網址",
        ),
    ),
    CheckSpec(
        id="service.trusted_proxies",
        scope=HOST_SCOPE,
        verifies=bilingual(
            (
                "When `GLM_PUBLIC_URL` starts with `https://`, `GLM_TRUSTED_PROXIES` is "
                "non-empty so forwarded HTTPS headers are honoured"
            ),
            (
                "當 `GLM_PUBLIC_URL` 以 `https://` "
                "開頭時，已設定 `GLM_TRUSTED_PROXIES` "
                "以信任反向代理標頭"
            ),
        ),
        fix=bilingual(
            (
                'Add `GLM_TRUSTED_PROXIES="127.0.0.1"` (or your proxy IP/CIDR) to '
                "`~/.config/google-lm/service.env`"
            ),
            (
                "在 `~/.config/google-lm/service.env` 加入 "
                '`GLM_TRUSTED_PROXIES="127.0.0.1"`（或反向代理主機的 IP／CIDR）'
            ),
        ),
    ),
    CheckSpec(
        id="service.authentication",
        scope=HOST_SCOPE,
        verifies=bilingual(
            (
                "`GLM_OWNER_TOKEN` is set and `GLM_AUTH_DISABLED=false` whenever listening "
                "publicly or when `GLM_PUBLIC_URL` is set"
            ),
            (
                "對外監聽或已設定 `GLM_PUBLIC_URL` 時，已設定 "
                "`GLM_OWNER_TOKEN` 且 "
                "`GLM_AUTH_DISABLED=false`"
            ),
        ),
        fix=bilingual(
            (
                "Set `GLM_OWNER_TOKEN` and `GLM_AUTH_DISABLED=false` in "
                "`~/.config/google-lm/service.env`"
            ),
            (
                "在 `~/.config/google-lm/service.env`"
                " 設定 `GLM_OWNER_TOKEN` 與 "
                "`GLM_AUTH_DISABLED=false`"
            ),
        ),
    ),
    CheckSpec(
        id="service.session_secret",
        scope=HOST_SCOPE,
        verifies=bilingual(
            "`GLM_SESSION_SECRET` is set for persistent, shared browser sessions",
            "已設定 `GLM_SESSION_SECRET`，使瀏覽器工作階段可持續並供多個行程共用",
        ),
        fix=bilingual(
            "Set an independent random `GLM_SESSION_SECRET` in the private `service.env`",
            "在私有 `service.env` 中設定獨立的隨機 `GLM_SESSION_SECRET`",
        ),
    ),
    CheckSpec(
        id="service.owner_token_length",
        scope=HOST_SCOPE,
        verifies=bilingual(
            "A configured owner token has at least 32 characters",
            "已設定的擁有者權杖至少有 32 個字元",
        ),
        fix=bilingual(
            "Replace a short owner token with a long, randomly generated value",
            "將過短的擁有者權杖換成較長的隨機產生值",
        ),
    ),
    CheckSpec(
        id="service.web",
        scope=HOST_SCOPE,
        verifies=bilingual(
            (
                "Built `index.html` exists and `build-info.json` commit matches the "
                "installed Python package commit"
            ),
            "前端建置 `index.html` 存在，且 `build-info.json` 的 commit 與 Python 套件一致",
        ),
        fix=bilingual(
            "Run `deploy/build.sh` or `./deploy/install.sh` from the repository checkout",
            "在程式目錄執行 `deploy/build.sh` 或 `./deploy/install.sh`",
        ),
    ),
    CheckSpec(
        id="service.units",
        scope=HOST_SCOPE,
        verifies=bilingual(
            (
                "When managed systemd unit files are installed, their contents match what "
                "this release renders"
            ),
            "若已安裝受管理的 systemd 服務單元檔案，確認其內容與目前版本所產生的設定一致",
        ),
        fix=bilingual(
            "Run `glm service refresh` (or `glm service refresh --system`)",
            "執行 `glm service refresh`（或 `glm service refresh --system`）",
        ),
    ),
    CheckSpec(
        id="service.embedding_file",
        scope=HOST_SCOPE,
        verifies=bilingual(
            (
                "When cached `multilingual_e5_small.onnx` is present, its SHA-256 checksum "
                "matches; if not downloaded yet, notes that `glm db init` will fetch it"
            ),
            (
                "若快取 `multilingual_e5_small.onnx` "
                "已存在則驗證 SHA-256 雜湊值；若尚未下載則提示將於 `glm "
                "db init` 時自動取得"
            ),
        ),
        fix=bilingual(
            (
                "If corrupted, remove the cached file under `~/.cache/google-lm/models/` and "
                "run `glm models fetch`"
            ),
            (
                "若快取檔案損毀，請刪除 "
                "`~/.cache/google-lm/models/` "
                "下的檔案並執行 `glm models fetch`"
            ),
        ),
    ),
    CheckSpec(
        id="service.disk",
        scope=HOST_SCOPE,
        verifies=bilingual(
            (
                "Filesystem containing "
                "`GLM_SPOOL_DIR` has at least 1 GiB "
                "free (`warning` below 1 GiB)"
            ),
            "`GLM_SPOOL_DIR` 所在檔案系統剩餘空間至少 1 GiB（低於 1 GiB 時發出 `warning`）",
        ),
        fix=bilingual(
            (
                "Free at least 1 GiB on the spool "
                "filesystem or point "
                "`GLM_SPOOL_DIR` at a larger disk"
            ),
            "在暫存目錄所在磁碟釋出至少 1 GiB 空間，或將 `GLM_SPOOL_DIR` 指向空間充足的磁碟",
        ),
    ),
    CheckSpec(
        id="service.backup",
        scope=HOST_SCOPE,
        verifies=bilingual(
            (
                "When `GLM_BACKUP_DIR` is set, verifies each configured notebook has a "
                "`<slug>-YYYYMMDDTHHMMSSZ[-N].glma` file at most "
                "`GLM_BACKUP_MAX_AGE_HOURS` (36 h) old; "
                "verifies file and record checksums within the deadline; no restore drill"
            ),
            (
                "設定 `GLM_BACKUP_DIR` "
                "時，確認每本已登記筆記本皆有不超過 "
                "`GLM_BACKUP_MAX_AGE_HOURS`（36 小時）的 "
                "`<slug>-YYYYMMDDTHHMMSSZ[-N].glma` 檔案；在期限內驗證檔案與記錄校驗碼，不執行還原"
            ),
        ),
        fix=bilingual(
            (
                'Run `glm archive backup --all --dir "$HOME/.local/share/google-lm/backups"` '
                "and check `glm service status`"
            ),
            (
                "執行 `glm archive backup --all --dir "
                '"$HOME/.local/share/google-lm/backu'
                'ps"`，並以 `glm service status` '
                "檢查備份計時器"
            ),
        ),
    ),
    CheckSpec(
        id="service.api",
        scope=HOST_SCOPE,
        verifies=bilingual(
            (
                "Local API `/api/v1/health` and owner `/api/v1/system/doctor` respond and "
                "match the installed commit"
            ),
            (
                "本機 API `/api/v1/health` 與擁有者端點 "
                "`/api/v1/system/doctor` 正常回應且版本 "
                "commit 相符"
            ),
        ),
        fix=bilingual(
            (
                "Start or restart the service (`glm up` or `glm service restart`) so the "
                "running API matches the installed release"
            ),
            (
                "啟動或重新啟動服務（`glm up` 或 `glm service "
                "restart`），使執行中的 API 與已安裝版本一致"
            ),
        ),
    ),
    CheckSpec(
        id="models.config",
        scope=HOST_SCOPE,
        verifies=bilingual(
            (
                "`models.toml` profiles and defaults parse, or (when `models.toml` is "
                "absent) CLI/API discovery finds at least one signed-in runner (`claude`, "
                "`codex`, `agy`, `grok`) or API key"
            ),
            (
                "`models.toml` 設定與預設槽位可正常解析，或（未建立 "
                "`models.toml` 時）自動偵測到至少一個已登入的 CLI "
                "工具（`claude`、`codex`、`agy`、`grok`）或 API 金鑰"
            ),
        ),
        fix=bilingual(
            (
                "Sign in to `claude`, `codex`, `agy`, or `grok`, or copy "
                "`models.toml.example` to `models.toml` and configure a profile"
            ),
            (
                "登入 `claude`、`codex`、`agy` 或 "
                "`grok`，或將 `models.toml.example` "
                "複製為 `models.toml` 並設定模型"
            ),
        ),
    ),
    CheckSpec(
        id="models.profile.<name>",
        scope=HOST_SCOPE,
        verifies=bilingual(
            (
                "Each profile's CLI runner is on `PATH` or its `api_key_env` variable is set. "
                "The input limit covers the fixed chat instructions"
            ),
            "各模型已安裝 CLI 工具或設定 API 金鑰，且輸入上限足以容納固定對話指令",
        ),
        fix=bilingual(
            (
                "Install the CLI runner and sign in, set the key named by `api_key_env` in "
                "`service.env`, or increase `max_input_tokens`"
            ),
            (
                "安裝 CLI 工具並登入、在 `service.env` 設定 `api_key_env` 指定的金鑰變數，"
                "或提高 `max_input_tokens`"
            ),
        ),
    ),
    CheckSpec(
        id="models.response.<name>",
        scope=HOST_SCOPE,
        verifies=bilingual(
            (
                "When `--models` is passed, the profile streams a response within "
                "`GLM_DOCTOR_MODEL_SECONDS` (`warning` if the `fast` slot takes > 2 s)"
            ),
            (
                "加上 `--models` 時，模型於 "
                "`GLM_DOCTOR_MODEL_SECONDS` "
                "期限內傳回首段文字（若 `fast` 槽位超過 2 "
                "秒則發出 `warning`）"
            ),
        ),
        fix=bilingual(
            (
                "Verify the runner login or API key, or choose a lower-latency profile for "
                "the `fast` slot"
            ),
            "確認 CLI 登入狀態或 API 金鑰，或為 `fast` 槽位選擇延遲較低的模型",
        ),
    ),
    CheckSpec(
        id="deadline",
        scope=HOST_SCOPE,
        verifies=bilingual(
            "Overall diagnostic run completes within `GLM_DOCTOR_TOTAL_SECONDS`",
            "整體診斷於 `GLM_DOCTOR_TOTAL_SECONDS` 時間上限內完成",
        ),
        fix=bilingual(
            (
                "Check network reachability and run "
                "`glm doctor --notebook <slug>` for "
                "the slow database"
            ),
            "檢查網路連線，並以 `glm doctor --notebook <slug>` 單獨檢測回應較慢的資料庫",
        ),
    ),
)


def render_check_table(language: str = "en") -> str:
    if language == "en":
        header = "| Check ID | Scope | What It Verifies | How to Fix `warning` / `failure` |"
    else:
        header = "| 檢查代號 | 範圍 | 檢查內容 | 修復方式（`warning` / `failure`） |"
    sep = "| :--- | :--- | :--- | :--- |"
    rows = [header, sep]
    for spec in CHECK_REGISTRY:
        rows.append(
            f"| `{spec.id}` | {spec.scope[language]} "
            f"| {spec.verifies[language]} | {spec.fix[language]} |"
        )
    return "\n".join(rows)


class Report(BaseModel):
    version: dict[str, Any]
    checked_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    duration_ms: float = 0
    checks: list[Check] = Field(default_factory=list)
    ok: bool = True


_inflight_runs: dict[tuple[str, str | None, bool], asyncio.Task[Report]] = {}
_run_lock: asyncio.Lock | None = None
_run_lock_loop: asyncio.AbstractEventLoop | None = None


def _get_run_lock() -> asyncio.Lock:
    global _run_lock, _run_lock_loop
    loop = asyncio.get_running_loop()
    if _run_lock is None or _run_lock_loop is not loop:
        _run_lock = asyncio.Lock()
        _run_lock_loop = loop
        _inflight_runs.clear()
    return _run_lock


class Doctor:
    def __init__(
        self,
        settings: Settings | None = None,
        options: OpsSettings | None = None,
        registry: DatabaseRegistry | None = None,
    ) -> None:
        self.settings = settings or Settings()
        self.options = options or OpsSettings()
        self._owns_registry = registry is None
        self.registry = registry or DatabaseRegistry(
            self.settings.model_copy(
                update={
                    "pool_max": 1,
                    "connect_timeout": self.options.doctor_check_seconds,
                    "query_timeout": self.options.doctor_check_seconds,
                }
            )
        )
        self.report = Report(version=identity())

    def add(
        self,
        id: str,
        status: Status,
        en: str,
        zh: str,
        action: tuple[str, str] | None = None,
        nb: str | None = None,
        **metrics: Any,
    ) -> None:
        self.report.checks.append(
            Check(
                id=id,
                status=status,
                notebook=nb,
                message=bilingual(en, zh),
                action=bilingual(*action) if action else None,
                metrics=metrics,
            )
        )

    def _is_private(self, path: Path, directory: bool = False) -> bool:
        path = path.expanduser()
        try:
            stat = path.stat()
            exists = path.is_dir() if directory else path.is_file()
            return bool(exists and not stat.st_mode & 0o077 and stat.st_uid == os.getuid())
        except OSError:
            return False

    def private(self, path: Path, label: str, directory: bool = False) -> bool:
        ok = self._is_private(path, directory)
        self.add(
            f"config.{label}",
            "ok" if ok else "failure",
            f"{label}: present and private" if ok else f"{label}: missing or not private",
            f"{label}：存在且僅擁有者可存取" if ok else f"{label}：不存在或權限過寬",
            None
            if ok
            else (
                f"Create {label} with mode {'700' if directory else '600'}; see docs/INSTALL.md.",
                f"請建立 {label}，權限設為 {'700' if directory else '600'}。"
                "詳見 docs/INSTALL.zh-TW.md。",
            ),
        )
        return ok

    def wallet(self, slug: str, config: DatabaseConfig) -> bool:
        exposed: list[str] = []
        try:
            args = config.connect_args()
            if not args["password"]:
                raise ValueError()
            secrets = [
                (Path(name).expanduser(), False)
                for name in (config.password_file, config.wallet_password_file)
                if name
            ]
            directory = Path(config.wallet_dir).expanduser() if config.wallet_dir else None
            pem = directory / "ewallet.pem" if directory else None
            tns = directory / "tnsnames.ora" if directory else None
            if directory and pem and tns:
                secrets += [(directory, True), (pem, False), (tns, False)]
            exposed = [str(path) for path, is_dir in secrets if not self._is_private(path, is_dir)]
            if exposed:
                raise PermissionError()
            if pem and tns:
                # A callback is essential: OpenSSL's default asks on the terminal.
                password = str(args.get("wallet_password") or "")
                context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
                context.load_cert_chain(str(pem), password=lambda: password)
                tns.read_bytes()
        except Exception:
            if exposed:
                names = ", ".join(exposed)
                self.add(
                    "config.credentials",
                    "failure",
                    f"Credential files are missing or readable by other users: {names}",
                    f"憑證檔案不存在，或其他使用者可以讀取：{names}",
                    (
                        "Make them private to the service user: chmod 600 for files, "
                        "chmod 700 for the wallet directory.",
                        "請只讓服務使用者存取：檔案設為 chmod 600，wallet 目錄設為 chmod 700。",
                    ),
                    slug,
                )
                return False
            self.add(
                "config.credentials",
                "failure",
                "Database credentials or wallet cannot be opened",
                "無法讀取資料庫憑證或開啟 wallet",
                (
                    (
                        "Set the database password and "
                        "wallet_password_env/file; check "
                        "the PEM wallet."
                    ),
                    "請設定資料庫密碼及 wallet_password_env/file，並確認 PEM wallet 可用。",
                ),
                slug,
            )
            return False
        self.add(
            "config.credentials",
            "ok",
            "Credentials and wallet are usable without prompting",
            "憑證與 wallet 可直接使用，不需互動輸入",
            nb=slug,
        )
        return True

    async def bounded(
        self, id: str, nb: str | None, operation: Callable[[], Awaitable[None]]
    ) -> None:
        try:
            async with asyncio.timeout(self.options.doctor_check_seconds):
                await operation()
        except Exception:
            self.add(
                id,
                "failure",
                "Check failed or exceeded its time limit",
                "檢查失敗或超過時間限制",
                (
                    "Check service logs and database connectivity, then run glm doctor again.",
                    "請檢查本機服務紀錄與資料庫連線，再執行 glm doctor。",
                ),
                nb,
            )

    async def database(
        self,
        slug: str,
        config: DatabaseConfig,
        discovered_migrations: list[migrations.Migration] | None,
        handler_kinds: tuple[str, ...] | None,
    ) -> None:
        maximum = (
            self.settings.pool_max * self.options.service_processes
            + self.settings.client_pool_max * self.options.client_processes
        )
        ok = maximum + 1 <= self.options.session_limit * 0.8
        self.add(
            "database.pool_budget",
            "ok" if ok else "warning",
            f"Pool budget: {maximum} + 1 doctor session / {self.options.session_limit}",
            f"連線預算：{maximum} + 1 個診斷連線／上限 {self.options.session_limit}",
            None
            if ok
            else (
                "Reduce configured pool sizes or process counts to leave session headroom.",
                "請調低設定的連線池大小或行程數，保留連線餘裕。",
            ),
            slug,
            maximum=maximum,
            limit=self.options.session_limit,
        )

        async def connect() -> None:
            async with self.registry.connection(slug) as conn:
                started = time.monotonic()
                await lifecycle.keepalive(conn)
                elapsed = round((time.monotonic() - started) * 1000, 1)
                self.add(
                    "database.connection",
                    "ok",
                    f"Oracle {conn.version}; round trip {elapsed} ms",
                    f"Oracle {conn.version}；往返 {elapsed} 毫秒",
                    nb=slug,
                    round_trip_ms=elapsed,
                    database_version=conn.version,
                )

        if config.cloud is not None:
            try:
                async with asyncio.timeout(self.options.doctor_check_seconds):
                    await connect()
            except Exception:
                self.add(
                    "database.connection",
                    "failure",
                    (
                        "Cloud database could not be reached (Always Free databases stop "
                        "after 7 idle days)"
                    ),
                    "無法連線至雲端資料庫（Always Free 資料庫閒置 7 天後會自動停止）",
                    (
                        f"Run glm cloud start {slug} to start the database, "
                        "then run glm doctor again.",
                        f"請執行 glm cloud start {slug} 啟動資料庫，再執行 glm doctor。",
                    ),
                    slug,
                    cloud_stopped=True,
                )
        else:
            await self.bounded("database.connection", slug, connect)
        if any(
            c.id == "database.connection" and c.notebook == slug and c.status == "failure"
            for c in self.report.checks
        ):
            return

        async def schema() -> None:
            if discovered_migrations is None:
                raise ValueError("Migration discovery failed")
            expected = {m.version: m for m in discovered_migrations}
            async with self.registry.connection(slug) as conn:
                installed = {int(r["version"]): r for r in await ops.schema(conn)}
            pending = sorted(expected.keys() - installed.keys())
            newer = sorted(installed.keys() - expected.keys())
            mismatch = [
                v
                for v in expected.keys() & installed.keys()
                if expected[v].checksum != installed[v]["checksum"]
                or expected[v].name != installed[v]["name"]
            ]
            ok = not (pending or newer or mismatch)
            command = f"glm db migrate {slug}"
            self.add(
                "database.schema",
                "ok" if ok else "failure",
                f"Schema {max(installed, default=0)}; updates pending: {len(pending)}; "
                f"unknown versions: {len(newer)}; changed files: {len(mismatch)}",
                f"結構版本 {max(installed, default=0)}；待更新數：{len(pending)}；"
                f"未知版本數：{len(newer)}；變更檔案數：{len(mismatch)}",
                None
                if ok
                else (
                    (
                        "Install matching software before starting the service."
                        if newer or mismatch
                        else f"Stop the service, run {command}, then start it."
                    ),
                    (
                        "請先安裝與資料庫相符的程式版本，再啟動服務。"
                        if newer or mismatch
                        else f"請停止服務，執行 {command} 後再啟動。"
                    ),
                ),
                slug,
                current=max(installed, default=0),
                expected=max(expected, default=0),
                pending=pending,
                unknown=newer,
                changed=mismatch,
            )

        await self.bounded("database.schema", slug, schema)

        async def privileges() -> None:
            if handler_kinds is None:
                raise ValueError("Job handler discovery failed")
            async with self.registry.connection(slug) as conn:
                result = await lifecycle.check(conn, self.settings, handler_kinds=handler_kinds)
            repairs = {spec.id: spec.fix for spec in CHECK_REGISTRY}
            for key, ok in result.checks.items():
                if key == "connectivity":
                    continue
                self.add(
                    f"database.{key}",
                    "ok" if ok else "failure",
                    f"{key}: {'available' if ok else 'missing or invalid'}",
                    f"{key}：{'可用' if ok else '缺少或無效'}",
                    None
                    if ok
                    else (
                        repairs[f"database.{key}"]["en"],
                        repairs[f"database.{key}"]["zh-Hant"],
                    ),
                    slug,
                )

        await self.bounded("database.privileges", slug, privileges)

        async def indexes() -> None:
            async with self.registry.connection(slug) as conn:
                info = await ops.indexes(conn)
            ok = info.get("valid") == 1 and not info.get("pending") and not info.get("errors")
            self.add(
                "database.text_index",
                "ok" if ok else "failure",
                f"Text index: valid={info.get('valid')}, backlog={info.get('pending')}, "
                f"errors={info.get('errors')}",
                f"全文索引：有效={info.get('valid')}、待處理={info.get('pending')}、錯誤={info.get('errors')}",
                None
                if ok
                else (
                    ("Check CTX_USER_INDEX_ERRORS; sync CHUNKS_TEXT_IDX with ctx_ddl.sync_index."),
                    (
                        "請檢查 CTX_USER_INDEX_ERRORS，並以 "
                        "ctx_ddl.sync_index 同步 "
                        "CHUNKS_TEXT_IDX。"
                    ),
                ),
                slug,
                **info,
            )

        await self.bounded("database.text_index", slug, indexes)

        async def storage() -> None:
            configured = int(config.quota_gb * 1024**3)
            async with self.registry.connection(slug) as conn:
                used = await ops.storage(conn)
                database_quota: int | None = None
                readable = True
                try:
                    database_quota = await ops.tablespace_quota(conn)
                except Exception:
                    readable = False
            if not readable:
                self.add(
                    "database.storage",
                    "warning",
                    "Storage: database quota unknown",
                    "儲存空間：資料庫配額未知",
                    (
                        "The database quota could not be read, so this check cannot "
                        "tell whether storage is within the limit.",
                        "無法讀取資料庫配額，因此無法判斷儲存空間是否仍在上限內。",
                    ),
                    slug,
                    used_bytes=used,
                    quota_bytes=None,
                    configured_quota_bytes=configured,
                    database_quota_bytes=None,
                )
                return
            effective = configured if database_quota is None else min(configured, database_quota)
            percent = 100.0 if effective <= 0 else used / effective * 100
            if database_quota is not None and database_quota < configured:
                limited = database_quota
                message = (
                    f"Storage: {percent:.1f}% of {_storage_amount(effective)} "
                    f"(the smaller of the {_storage_amount(limited)} database quota "
                    f"and the {config.quota_gb:g} GiB configured budget)",
                    f"儲存空間：已用 {percent:.1f}%，上限 {_storage_amount(effective)}"
                    f"（資料庫配額 {_storage_amount(limited)} 與設定預算 "
                    f"{config.quota_gb:g} GiB 中較小者）",
                )
                remedy = (
                    "Archive and remove unneeded sources. The database quota is smaller "
                    "than the configured budget.",
                    "請先備份並移除不需要的來源。資料庫配額小於設定的預算。",
                )
            else:
                message = (
                    f"Storage: {percent:.1f}% of {config.quota_gb:g} GiB",
                    f"儲存空間：已用 {percent:.1f}%，配額 {config.quota_gb:g} GiB",
                )
                remedy = (
                    "Archive and remove unneeded sources before the quota fills.",
                    "請先備份並移除不需要的來源，避免用完配額。",
                )
            self.add(
                "database.storage",
                "warning" if percent >= 80 else "ok",
                message[0],
                message[1],
                remedy if percent >= 80 else None,
                slug,
                used_bytes=used,
                quota_bytes=effective,
                configured_quota_bytes=configured,
                database_quota_bytes=database_quota,
            )

        await self.bounded("database.storage", slug, storage)

        async def sessions() -> None:
            try:
                async with self.registry.connection(slug) as conn:
                    used = await ops.sessions(conn)
            except Exception:
                self.add(
                    "database.sessions",
                    "warning",
                    "Database-wide session count is unavailable",
                    "無法取得全資料庫的連線數",
                    (
                        "Check sessions in the database console; no extra grants needed.",
                        "請在資料庫主控台查看連線數；應用程式帳號不需額外授權。",
                    ),
                    slug,
                    used=None,
                    limit=self.options.session_limit,
                )
                return
            high = used >= self.options.session_limit * 0.8
            self.add(
                "database.sessions",
                "warning" if high else "ok",
                f"Database sessions: {used} / {self.options.session_limit}",
                f"資料庫連線數：{used}／{self.options.session_limit}",
                ("Reduce other clients or pool sizes.", "請減少其他用戶端或連線池大小。")
                if high
                else None,
                slug,
                used=used,
                limit=self.options.session_limit,
            )

        await self.bounded("database.sessions", slug, sessions)

        async def work() -> None:
            async with self.registry.connection(slug) as conn:
                info = await ops.work(conn)
            now = info["db_time"]
            if now.tzinfo is None:
                now = now.replace(tzinfo=UTC)
            seen = info["worker_seen"]
            if seen and seen.tzinfo is None:
                seen = seen.replace(tzinfo=UTC)
            age = (now - seen).total_seconds() if seen else None
            alive = age is not None and age < 180
            self.add(
                "work.worker",
                "ok" if alive else "failure",
                "Worker seen within 3 minutes" if alive else "No worker heartbeat within 3 minutes",
                "3 分鐘內有背景工作程序回報" if alive else "超過 3 分鐘未收到背景工作程序回報",
                None
                if alive
                else (
                    "Run glm up or glm service restart; inspect glm service logs.",
                    "請執行 glm up 或 glm service restart，並查看 glm service logs。",
                ),
                slug,
                last_seen=seen.isoformat() if seen else None,
                age_seconds=age,
            )
            oldest_dt = info["oldest"]
            if oldest_dt and oldest_dt.tzinfo is None:
                oldest_dt = oldest_dt.replace(tzinfo=UTC)
            oldest = (now - oldest_dt).total_seconds() if oldest_dt else 0
            for key, bad, en, zh, action in [
                (
                    "waiting",
                    oldest > 300,
                    f"{info['waiting']} jobs waiting; oldest {oldest:.0f} s",
                    f"{info['waiting']} 個工作待處理；最久 {oldest:.0f} 秒",
                    (
                        "Check worker capacity and database connectivity.",
                        "請檢查背景工作程序的容量與資料庫連線。",
                    ),
                ),
                (
                    "expired",
                    bool(info["expired"]),
                    f"{info['expired']} expired running leases",
                    f"{info['expired']} 個執行中的工作租約已過期",
                    (
                        "Start a worker to recover expired leases.",
                        "請啟動背景工作程序，讓過期工作重新排入佇列。",
                    ),
                ),
                (
                    "overdue",
                    bool(info["overdue"]),
                    f"{info['overdue']} schedules overdue by 5 minutes",
                    f"{info['overdue']} 個排程已延遲超過 5 分鐘",
                    (
                        "Start a worker and check schedule handlers.",
                        "請啟動背景工作程序並檢查排程處理器。",
                    ),
                ),
                (
                    "streaming",
                    bool(info["streaming"]),
                    f"{info['streaming']} answers streaming for over 10 minutes",
                    f"{info['streaming']} 個回答已串流超過 10 分鐘",
                    (
                        "Inspect API logs and cancel the affected answer before retrying.",
                        "請查看 API 紀錄，取消受影響的回答後再重試。",
                    ),
                ),
                (
                    "failed",
                    bool(info["failed"]),
                    f"Jobs failed in the last 24 hours: {sum(info['failed'].values())}",
                    f"最近 24 小時失敗的工作數：{sum(info['failed'].values())}",
                    (
                        "Inspect failed jobs in Activity; fix the cause before retrying.",
                        "請在筆記本的工作紀錄查看失敗工作，排除原因後再重試。",
                    ),
                ),
            ]:
                self.add(
                    f"work.{key}",
                    "warning" if bad else "ok",
                    en,
                    zh,
                    action if bad else None,
                    slug,
                    count=info[key],
                    oldest_seconds=oldest if key == "waiting" else None,
                )
            skew = abs((datetime.now(UTC) - now).total_seconds())
            self.add(
                "service.clock",
                "failure" if skew > 300 else "ok",
                f"Clock difference from Oracle: {skew:.0f} s",
                f"與 Oracle 的時鐘差：{skew:.0f} 秒",
                ("Enable time synchronization on this host.", "請啟用本機時間同步。")
                if skew > 300
                else None,
                slug,
                difference_seconds=round(skew),
            )

        await self.bounded("work.worker", slug, work)

        async def channels() -> None:
            async with self.registry.connection(slug) as conn:
                active = await ops.channel_bindings(conn)
            configured: set[str] = set()
            with suppress(Exception):
                configured = set(channel_accounts())
            unconfigured = [
                {
                    "id": str(row["id"]),
                    "account": str(row["account"]),
                    "channel": str(row["channel"]),
                    "chat_id": str(row["chat_id"]),
                    "chat_title": str(row["chat_title"] or ""),
                }
                for row in active
                if str(row["account"]) not in configured
            ]
            if unconfigured:
                listed = ", ".join(f"{b['account']}:{b['chat_id']}" for b in unconfigured)
                self.add(
                    "channels.bindings",
                    "warning",
                    f"Channel bindings with unconfigured accounts: {listed}",
                    f"通道綁定的帳號未在此主機設定：{listed}",
                    (
                        f"Configure the account in channels.toml or run "
                        f"glm channel unbind {slug} <binding-id>.",
                        f"請在 channels.toml 設定該帳號，或執行 "
                        f"glm channel unbind {slug} <binding-id>。",
                    ),
                    slug,
                    active=len(active),
                    unconfigured=unconfigured,
                )
            else:
                self.add(
                    "channels.bindings",
                    "ok",
                    f"Channel bindings: {len(active)} active",
                    f"通道綁定：{len(active)} 個啟用中",
                    nb=slug,
                    active=len(active),
                    unconfigured=[],
                )

        await self.bounded("channels.bindings", slug, channels)
        if config.cloud or config.wallet_dir:
            stop = datetime.now(UTC) + timedelta(days=7)
            self.add(
                "database.inactivity",
                "ok",
                "If Always Free, this connection restarts the 7-day inactivity window "
                f"(approximately {stop.date()}).",
                f"若為 Always Free，本次連線會重新計算 7 天閒置期限（約至 {stop.date()}）。",
                nb=slug,
                estimated_stop_at=stop.isoformat(),
                estimated=True,
            )

    async def model_checks(self, spend: bool) -> None:
        models_file = ModelSettings().models_file.expanduser()
        profiles = Profiles()
        if not models_file.exists():
            listing = await profiles.listing()
            available_names = [i.name for i in listing.items if i.available]
            if not available_names:
                self.add(
                    "models.config",
                    "failure",
                    "No signed-in CLI runner or API key found",
                    "找不到已登入的命令列模型工具或 API 金鑰",
                    (
                        (
                            "Sign in to claude, codex, agy or grok, or copy "
                            "models.toml.example to models.toml."
                        ),
                        (
                            "請登入 claude、codex、agy 或 grok，或將 "
                            "models.toml.example 複製為 "
                            "models.toml。"
                        ),
                    ),
                )
                return
            joined = ", ".join(available_names)
            self.add(
                "models.config",
                "ok",
                f"Model discovery active; available: {joined}",
                f"已啟用模型自動偵測；可用：{joined}",
            )
        else:
            try:
                profiles.load()
                if not profiles.profiles:
                    raise ValueError()
                for name in profiles.defaults.values():
                    if name not in profiles.profiles:
                        raise ValueError()
            except Exception:
                self.add(
                    "models.config",
                    "failure",
                    "No usable model configuration",
                    "沒有可用的模型設定",
                    (
                        (
                            "Configure models.toml with at "
                            "least one profile and valid "
                            "default slots."
                        ),
                        "請在 models.toml 設定至少一個模型，並確認預設槽位名稱正確。",
                    ),
                )
                return
            self.add(
                "models.config",
                "ok",
                "Model profiles and defaults parse",
                "模型設定與預設槽位可正確讀取",
            )

        # Every listed profile can be selected as the chat writer.
        instruction_cost = estimate_tokens(SYSTEM)

        async def check(name: str) -> None:
            profile = profiles.profiles[name]
            key = profile.api_key_env or (
                "ANTHROPIC_API_KEY" if profile.provider == "anthropic" else None
            )
            available = (
                bool(cli.binary(profile.runner or ""))
                if profile.provider == "cli"
                else (key is None or bool(os.getenv(key)))
            )
            check_id = f"models.profile.{name}"
            cap = profile.max_input_tokens
            if not available:
                self.add(
                    check_id,
                    "failure",
                    f"{name}: command/key missing",
                    f"{name}：缺少指令／金鑰",
                    (
                        "Install the command and sign in, or set its API key environment variable.",
                        "請安裝模型指令並登入，或設定 API 金鑰環境變數。",
                    ),
                )
            elif cap is not None and cap < instruction_cost:
                self.add(
                    check_id,
                    "warning",
                    f"{name} allows {cap} tokens. Chat instructions need about {instruction_cost}.",
                    f"{name} 上限為 {cap} 個 token，對話指令約需 {instruction_cost} 個。",
                    (
                        "Increase max_input_tokens to include the question, history and passages.",
                        "請提高 max_input_tokens，為問題、對話紀錄及來源段落保留空間。",
                    ),
                )
            else:
                self.add(
                    check_id, "ok", f"{name}: command/key present", f"{name}：指令／金鑰已設定"
                )
            if not spend or not available:
                return
            started = time.monotonic()
            first = None
            try:
                async with asyncio.timeout(self.options.doctor_model_seconds):
                    if profile.provider == "fake" and profile.delay:
                        await asyncio.sleep(profile.delay)
                    async with aclosing(
                        profiles.build(profile).stream(
                            "Reply only with OK.",
                            [Turn(role="user", content="Say OK.")],
                            Options(max_output_tokens=32),
                        )
                    ) as events:
                        async for event in events:
                            if isinstance(event, (Delta, Final)) and event.text and first is None:
                                first = time.monotonic() - started
                if first is None:
                    raise ValueError()
                # listing() applies the actual fallback order when no explicit fast slot exists.
                fast = profiles.defaults.get("fast")
                if fast is None:
                    fast = (await profiles.listing()).defaults["fast"]
                slow = name == fast and first > 2
                self.add(
                    f"models.response.{name}",
                    "warning" if slow else "ok",
                    f"{name}: first text {first:.2f} s; fast is slow above 2 s",
                    f"{name}：首段文字 {first:.2f} 秒；fast 超過 2 秒視為偏慢",
                    ("Choose a faster profile for the fast slot.", "請為 fast 槽位選擇較快的模型。")
                    if slow
                    else None,
                    first_text_ms=round(first * 1000),
                )
            except Exception:
                self.add(
                    f"models.response.{name}",
                    "failure",
                    f"{name}: no successful response within the deadline",
                    f"{name}：未在期限內成功回應",
                    (
                        "Check this profile's login, key and model name.",
                        "請檢查此模型的登入狀態、金鑰及模型名稱。",
                    ),
                )

        await run_checks(check(name) for name in profiles.profiles)

    async def service(self, has_notebooks: bool = True, notebooks: list[str] | None = None) -> None:
        async def page_renderer() -> None:
            reason = await Renderer().check()
            zh_parts: list[str] = []
            if reason:
                if "Node.js 24" in reason or "Node 24" in reason:
                    zh_parts.append("頁面轉譯需要 Node.js 24 以上版本")
                if "libseccomp" in reason or "Linux seccomp" in reason:
                    zh_parts.append("隔離的頁面轉譯器需要 Linux libseccomp（libseccomp.so.2）")
                if "not built" in reason or "make web" in reason:
                    zh_parts.append("頁面轉譯器尚未建置（請執行 make web）")
            zh_reason = "；".join(zh_parts) if zh_parts else (reason or "")
            self.add(
                "service.page_renderer",
                "failure" if reason else "ok",
                reason or "Isolated page renderer is available",
                f"隔離的頁面轉譯器無法使用：{zh_reason}" if reason else "隔離的頁面轉譯器可使用",
                (
                    "Install Node 24 or newer and libseccomp2 (Debian/Ubuntu) or "
                    "libseccomp (Fedora); run make web.",
                    "請安裝 Node 24 以上與 libseccomp2（Debian/Ubuntu）或 "
                    "libseccomp（Fedora），再執行 make web。",
                )
                if reason
                else None,
            )

        await self.bounded("service.page_renderer", None, page_renderer)
        public = self.settings.host not in {"localhost", "127.0.0.1", "::1"}
        try:
            public = not ipaddress.ip_address(self.settings.host).is_loopback
        except ValueError:
            pass
        public_url = self.options.public_url
        trusted_proxies = self.options.trusted_proxies.strip()
        if not public_url or not trusted_proxies:
            with suppress(OSError, ValueError):
                env_vals = environment.read(self.options.config_dir.expanduser() / "service.env")
                if not public_url:
                    public_url = env_vals.get("GLM_PUBLIC_URL")
                if not trusted_proxies:
                    trusted_proxies = (env_vals.get("GLM_TRUSTED_PROXIES") or "").strip()
        https_public = bool(public_url and public_url.lower().startswith("https://"))
        published = public or bool(public_url)
        auth_ok = not published or (
            self.settings.owner_token is not None and not self.settings.auth_disabled
        )
        for id, ok, en, zh, action in [
            (
                "public_url",
                not public or bool(public_url),
                "Public address configured",
                "公開網址已設定",
                (
                    "Set GLM_PUBLIC_URL to the external HTTPS origin.",
                    "請將 GLM_PUBLIC_URL 設為對外的 HTTPS 網址。",
                ),
            ),
            (
                "trusted_proxies",
                not https_public or bool(trusted_proxies),
                "Trusted proxy configured"
                if (not https_public or bool(trusted_proxies))
                else "HTTPS public address requires GLM_TRUSTED_PROXIES so browser writes succeed",
                "已設定受信任反向代理"
                if (not https_public or bool(trusted_proxies))
                else "使用 HTTPS 公開網址時必須設定 GLM_TRUSTED_PROXIES，瀏覽器寫入才能通過驗證",
                (
                    ('Add GLM_TRUSTED_PROXIES="127.0.0.1" to service.env (or your proxy host IP).'),
                    (
                        "請在 service.env 加入 "
                        'GLM_TRUSTED_PROXIES="127.0.0.1"（或反向'
                        "代理主機的 IP）。"
                    ),
                ),
            ),
            (
                "authentication",
                auth_ok,
                "Owner authentication is enabled"
                if auth_ok
                else (
                    "Authentication is disabled while a public URL is configured"
                    if (self.settings.auth_disabled and public_url)
                    else "Public listener requires owner authentication"
                ),
                "已啟用擁有者驗證"
                if auth_ok
                else (
                    "已設定公開網址時不可停用身分驗證"
                    if (self.settings.auth_disabled and public_url)
                    else "對外監聽必須啟用擁有者驗證"
                ),
                (
                    (
                        "Set GLM_OWNER_TOKEN and GLM_AUTH_DISABLED=false before publishing "
                        "the service."
                    ),
                    "對外公開服務前，請設定 GLM_OWNER_TOKEN 與 GLM_AUTH_DISABLED=false。",
                ),
            ),
        ]:
            self.add(f"service.{id}", "ok" if ok else "failure", en, zh, None if ok else action)
        browser_settings = BrowserSettings()
        persistent_sessions = bool(browser_settings.session_secret)
        self.add(
            "service.session_secret",
            "ok" if persistent_sessions else "warning",
            "A configured session secret keeps browser sessions across restarts and processes"
            if persistent_sessions
            else "A random process-local session secret is used; sessions end on restart "
            "and cannot be shared across processes",
            "已設定工作階段密鑰，瀏覽器工作階段可在重新啟動後及多個行程間共用"
            if persistent_sessions
            else "使用行程內的隨機工作階段密鑰；重新啟動後工作階段結束，且無法跨行程共用",
            None
            if persistent_sessions
            else (
                "Set an independent random GLM_SESSION_SECRET in the private service.env.",
                "請在私有 service.env 中設定獨立的隨機 GLM_SESSION_SECRET。",
            ),
        )
        owner = self.settings.owner_token
        short_owner = owner is not None and len(owner.get_secret_value()) < 32
        self.add(
            "service.owner_token_length",
            "warning" if short_owner else "ok",
            "Owner token is short; use a long random value"
            if short_owner
            else "Owner token length is adequate or no owner token is configured",
            "擁有者權杖過短；請使用較長的隨機值"
            if short_owner
            else "擁有者權杖長度足夠，或尚未設定擁有者權杖",
            (
                "Replace the owner token with a long, randomly generated value.",
                "請將擁有者權杖換成較長的隨機產生值。",
            )
            if short_owner
            else None,
        )
        info = self.report.version
        web = browser_settings.web_dist
        ok = (
            (web / "index.html").is_file()
            and bool(info.get("web_built_at"))
            and (info.get("web_commit") == info["commit"] and info["commit"] != "unknown")
        )
        self.add(
            "service.web",
            "ok" if ok else "failure",
            "Web build matches this installation"
            if ok
            else "Web build is missing or does not match",
            "網頁建置版本與本機相符" if ok else "缺少網頁建置，或版本不符",
            None
            if ok
            else (
                "Run deploy/build.sh from this checkout.",
                "請在此程式目錄執行 deploy/build.sh。",
            ),
            **info,
        )
        path = (
            self.settings.onnx_model_path
            or self.settings.model_cache / "multilingual_e5_small.onnx"
        ).expanduser()

        async def model_file() -> None:
            if not path.exists():
                self.add(
                    "service.embedding_file",
                    "ok",
                    (
                        "Embedding model cache will be "
                        "fetched when a notebook database "
                        "is initialized"
                    ),
                    "嵌入模型快取將於首次初始化筆記本資料庫時下載",
                )
                return
            # File digest runs off the event loop; no downloads or cloud requests.
            await asyncio.to_thread(models.verify_file, path)
            self.add(
                "service.embedding_file",
                "ok",
                "Cached embedding file checksum verified",
                "嵌入模型快取檔案的雜湊值正確",
            )

        await self.bounded("service.embedding_file", None, model_file)
        spool = self.settings.spool_dir.expanduser()
        while not spool.exists() and spool != spool.parent:
            spool = spool.parent
        free = shutil.disk_usage(spool).free
        ok = free >= 1024**3
        self.add(
            "service.disk",
            "ok" if ok else "warning",
            f"Temporary disk: {free / 1024**3:.1f} GiB free",
            f"暫存磁碟：剩餘 {free / 1024**3:.1f} GiB",
            None
            if ok
            else (
                "Free at least 1 GiB on the spool filesystem.",
                "請在暫存目錄所在磁碟保留至少 1 GiB 空間。",
            ),
            free_bytes=free,
        )
        sane = datetime.now(UTC).year >= 2026
        self.add(
            "service.clock_local",
            "ok" if sane else "failure",
            "Local clock has a plausible date; Oracle checks measure skew",
            "本機日期合理；資料庫檢查會量測時鐘差",
            None if sane else ("Enable time synchronization.", "請啟用時間同步。"),
        )
        from glm.ops import service as service_ops

        unit_name = os.environ.get("GLM_SERVICE_NAME", "google-lm")
        inst = service_ops.Installation(unit_name, False)
        if self.options.config_dir != OpsSettings().config_dir:
            inst.config = inst.expand(self.options.config_dir)
        owned = inst.owned()
        if not owned:
            sys_inst = service_ops.Installation(unit_name, True)
            if self.options.config_dir != OpsSettings().config_dir:
                sys_inst.config = sys_inst.expand(self.options.config_dir)
            if sys_inst.owned():
                inst = sys_inst
                owned = sys_inst.owned()
        refresh_cmd = (
            f"glm service refresh{' --system' if inst.system else ''}"
            f"{f' --name {inst.name}' if inst.name != 'google-lm' else ''}"
        )
        refresh_action = (
            f"Run {refresh_cmd} to rewrite the unit files.",
            f"請執行 {refresh_cmd} 重新產生服務單元檔案。",
        )
        if not owned:
            self.add(
                "service.units",
                "ok",
                "No managed systemd unit files installed",
                "尚未安裝受管理的 systemd 服務單元檔案",
            )
        else:
            try:
                expected_units = inst.render_owned()
            except service_ops.UnitExecutableError:
                self.add(
                    "service.units",
                    "warning",
                    "systemd cannot run an executable here. Check GLM_SERVICE_EXECUTABLE.",
                    "systemd 無法執行此路徑的程式。請檢查 GLM_SERVICE_EXECUTABLE。",
                    refresh_action,
                )
            except service_ops.UnitPathError:
                reset_command = inst.reset_path_command()
                self.add(
                    "service.units",
                    "warning",
                    "Managed service units have invalid, duplicate or conflicting PATH settings",
                    "受管理的服務單元有無效、重複或互相衝突的 PATH 設定",
                    (
                        f"Review the shell PATH before running {reset_command}.",
                        f"請先確認 shell 的 PATH，再執行 {reset_command}。",
                    ),
                )
            except ValueError as exc:
                self.add(
                    "service.units",
                    "warning",
                    f"Installed systemd units need attention: {exc}",
                    f"已安裝的 systemd 服務單元需要處理：{exc}",
                    refresh_action,
                )
            else:
                assert inst.directory is not None
                drifted = [
                    name
                    for name, content in expected_units.items()
                    if not (inst.directory / name).is_file()
                    or (inst.directory / name).is_symlink()
                    or (inst.directory / name).read_text() != content
                ]
                if drifted:
                    joined = ", ".join(drifted)
                    self.add(
                        "service.units",
                        "warning",
                        f"Installed systemd unit files differ from this release: {joined}",
                        f"已安裝的 systemd 服務單元檔案與目前版本不一致：{joined}",
                        refresh_action,
                        units=drifted,
                    )
                else:
                    self.add(
                        "service.units",
                        "ok",
                        "Installed systemd unit files match this release",
                        "已安裝的 systemd 服務單元檔案與目前版本一致",
                    )
        backup_dir = self.options.backup_dir
        passphrase_file = self.options.archive_passphrase_file
        if backup_dir is None or passphrase_file is None:
            with suppress(OSError, ValueError):
                env_vals = environment.read(self.options.config_dir.expanduser() / "service.env")
                if backup_dir is None and env_vals.get("GLM_BACKUP_DIR"):
                    backup_dir = Path(env_vals["GLM_BACKUP_DIR"])
                if passphrase_file is None and env_vals.get("GLM_ARCHIVE_PASSPHRASE_FILE"):
                    passphrase_file = Path(env_vals["GLM_ARCHIVE_PASSPHRASE_FILE"])
        from glm.archive.backup import backup_timestamp, backups_of
        from glm.ops.backups import inspect

        action = (
            "Run glm service install --backup-dir <dir>; see docs/BACKUP.md for a restore drill.",
            "請執行 glm service install --backup-dir <dir>；還原演練請見 docs/BACKUP.md。",
        )
        if backup_dir is None:
            self.add("service.backup", "warning", "Backups are not set up", "尚未設定備份", action)
        else:
            directory = backup_dir.expanduser()
            passphrase_ready = False
            if passphrase_file is not None:
                from glm.archive.crypto import MIN_PASSPHRASE

                problem = _passphrase_file_problem(passphrase_file.expanduser())
                if problem is None:
                    passphrase_ready = True
                elif problem == "missing":
                    # The timer reads this file for every run: without it every backup fails.
                    self.add(
                        "service.backup",
                        "failure",
                        f"The passphrase file {passphrase_file} does not exist; "
                        "every backup will fail.",
                        f"通行密語檔案 {passphrase_file} 不存在；每次備份都會失敗。",
                        (
                            "Create it (one line, readable only by this account) or remove "
                            "GLM_ARCHIVE_PASSPHRASE_FILE from service.env.",
                            "請建立該檔案（一行，只有此帳號可讀），或從 service.env 移除 "
                            "GLM_ARCHIVE_PASSPHRASE_FILE。",
                        ),
                        passphrase_file=str(passphrase_file),
                    )
                else:
                    short = problem == "short"
                    self.add(
                        "service.backup",
                        "failure",
                        (
                            "The passphrase file's first line is shorter than "
                            f"{MIN_PASSPHRASE} characters; every backup will fail."
                            if short
                            else f"The passphrase file {passphrase_file} cannot be read; "
                            "every backup will fail."
                        ),
                        (
                            f"通行密語檔案的第一行短於 {MIN_PASSPHRASE} 個字元；每次備份都會失敗。"
                            if short
                            else f"無法讀取通行密語檔案 {passphrase_file}；每次備份都會失敗。"
                        ),
                        (
                            "Put one line of at least "
                            f"{MIN_PASSPHRASE} characters in that file, readable only by "
                            "this account, or remove GLM_ARCHIVE_PASSPHRASE_FILE from "
                            "service.env.",
                            "請在該檔案寫入至少 "
                            f"{MIN_PASSPHRASE} 個字元的一行，且只有此帳號可讀，或從 "
                            "service.env 移除 GLM_ARCHIVE_PASSPHRASE_FILE。",
                        ),
                        passphrase_file=str(passphrase_file),
                    )
            if passphrase_file is None:
                self.add(
                    "service.backup",
                    "warning",
                    "No passphrase file: backups are unencrypted and omit credentials.",
                    "尚未設定通行密語檔案：備份不會加密，也不會包含憑證。",
                    action,
                )
            elif passphrase_ready:
                self.add(
                    "service.backup",
                    "ok",
                    "Future backups are encrypted and include credentials.",
                    "後續備份會加密並包含憑證。",
                    action,
                )

            async def backup_check(slug: str) -> None:
                try:
                    files = backups_of(directory, slug) if directory.exists() else []
                    if not files:
                        self.add(
                            "service.backup",
                            "warning",
                            "No backup yet",
                            "尚無備份",
                            action,
                            nb=slug,
                            state="no_backup",
                        )
                        return
                    path = files[-1]
                    created = backup_timestamp(path, slug)
                    age = (datetime.now(UTC) - created).total_seconds() / 3600
                    result = await inspect(path, passphrase_file, self.options.doctor_check_seconds)
                    verified = result.get("verified")
                    status: Status = "failure" if verified is False else "warning"
                    if verified and age <= self.options.backup_max_age_hours:
                        status = "ok"
                    encryption = {
                        True: "encrypted",
                        False: "unencrypted",
                        None: "encryption unknown",
                    }[result.get("encrypted")]
                    credentials = {
                        True: "includes credentials",
                        False: "without credentials",
                        None: "credentials unknown",
                    }[result.get("with_credentials")]
                    verdict = {
                        True: "verified",
                        False: "verification failed",
                        None: "verification incomplete",
                    }[verified]
                    verdict_zh = {True: "驗證通過", False: "驗證失敗", None: "驗證未完成"}[verified]
                    encrypted_zh = {True: "已加密", False: "未加密", None: "加密狀態未知"}[
                        result.get("encrypted")
                    ]
                    credentials_zh = {True: "包含憑證", False: "不含憑證", None: "憑證狀態未知"}[
                        result.get("with_credentials")
                    ]
                    self.add(
                        "service.backup",
                        status,
                        f"{path.name}: {age:.1f} hours old; {verdict}; "
                        f"{encryption}; {credentials}. "
                        "Checks file and record checksums; does not test a database restore.",
                        f"{path.name}：距今 {age:.1f} 小時；{verdict_zh}；"
                        f"{encrypted_zh}；{credentials_zh}。"
                        "檢查整個檔案與記錄校驗碼，不測試資料庫還原。",
                        action,
                        nb=slug,
                        file=str(path),
                        age_hours=age,
                        verification_seconds=self.options.doctor_check_seconds,
                        **result,
                    )
                except OSError:
                    self.add(
                        "service.backup",
                        "failure",
                        "Backup directory cannot be read",
                        "無法讀取備份目錄",
                        action,
                        nb=slug,
                    )

            limit = asyncio.Semaphore(2)

            async def limited_backup(slug: str) -> None:
                async with limit:
                    await backup_check(slug)

            await run_checks(limited_backup(slug) for slug in notebooks or [])
            from glm.ops.backups import unit_results

            for unit, result in await unit_results(self.options.doctor_check_seconds):
                self.add(
                    "service.backup",
                    "ok" if result == "success" else "failure",
                    f"{unit}: last backup service result: {result}",
                    f"{unit}：最近一次備份服務結果：{result}",
                    action,
                    unit=unit,
                    result=result,
                )

        async def api() -> None:
            host = self.settings.host
            if host in {"0.0.0.0", "::"}:
                host = "127.0.0.1" if host == "0.0.0.0" else "[::1]"
            elif ":" in host:
                host = f"[{host}]"
            owner = self.settings.owner_token
            if owner is not None:
                token = owner_secret(owner)
            else:
                token = None
                with suppress(OSError, ValueError):
                    token = owner_secret(
                        environment.read(self.options.config_dir.expanduser() / "service.env").get(
                            "GLM_OWNER_TOKEN"
                        )
                    )
            headers: list[tuple[bytes, bytes]] = [(b"x-glm-doctor-probe", b"1")]
            if token is not None:
                headers.append((b"authorization", b"Bearer " + token.encode("utf-8")))
            try:
                async with httpx.AsyncClient(
                    timeout=self.options.doctor_check_seconds, trust_env=False
                ) as client:
                    health = await client.get(f"http://{host}:{self.settings.port}/api/v1/health")
                    health.raise_for_status()
                    if health.json() != {"status": "ok"}:
                        raise ValueError()
                    result = await client.get(
                        f"http://{host}:{self.settings.port}/api/v1/system/doctor",
                        headers=headers,
                    )
                    result.raise_for_status()
                    data = result.json()
                    if data.get("version", {}).get("commit") != info["commit"]:
                        raise ValueError()
            except httpx.ConnectError:
                if not has_notebooks:
                    self.add(
                        "service.api",
                        "warning",
                        "API service is not started yet",
                        "API 服務尚未啟動",
                        (
                            (
                                "Configure a database first, then start the service with glm "
                                "service install or glm up."
                            ),
                            "請先設定資料庫，再以 glm service install 或 glm up 啟動服務。",
                        ),
                    )
                    return
                raise
            self.add("service.api", "ok", "API answers with this version", "API 可回應，且版本相符")

        await self.bounded("service.api", None, api)

    async def run(self, notebook: str | None = None, models: bool = False) -> Report:
        lock = _get_run_lock()
        key = (str(self.settings.databases_file.expanduser()), notebook, models)
        existing = _inflight_runs.get(key)
        if existing is not None and not existing.done():
            return await asyncio.shield(existing)
        task = asyncio.create_task(self._run_locked(lock, notebook, models))
        if not self._owns_registry:
            self.registry.track_background(task)
        _inflight_runs[key] = task

        def finished(result: asyncio.Task[Report]) -> None:
            if _inflight_runs.get(key) is result:
                _inflight_runs.pop(key, None)
            if not result.cancelled():
                result.exception()  # Observe errors even when every caller has disconnected.

        task.add_done_callback(finished)
        return await asyncio.shield(task)

    async def _run_locked(
        self, lock: asyncio.Lock, notebook: str | None = None, models: bool = False
    ) -> Report:
        async with lock:
            return await self._run_once(notebook, models)

    async def _run_once(self, notebook: str | None = None, models: bool = False) -> Report:
        started = time.monotonic()
        self.private(self.options.config_dir, "directory", True)
        self.private(self.settings.databases_file, "databases")
        models_file = ModelSettings().models_file.expanduser()
        if models_file.exists():
            self.private(models_file, "models")
        else:
            self.add(
                "config.models",
                "ok",
                "models: discovery enabled (models.toml not present)",
                "models：已啟用自動偵測（未建立 models.toml）",
            )
        env_file = self.options.config_dir.expanduser() / "service.env"
        if env_file.exists():
            self.private(env_file, "service.env")
        tasks: list[asyncio.Task[None]] = []
        try:
            async with asyncio.timeout(self.options.doctor_total_seconds):
                try:
                    entries = await self.registry.entries()
                except Exception:
                    self.add(
                        "config.registry",
                        "failure",
                        "Database registry does not parse",
                        "無法解析資料庫連線設定",
                        (
                            "Fix databases.toml syntax and password sources.",
                            "請修正 databases.toml 語法及密碼來源。",
                        ),
                    )
                    entries = {}
                else:
                    self.add(
                        "config.registry",
                        "ok" if entries else "warning",
                        f"Registry: {len(entries)} notebooks"
                        if entries
                        else "No notebooks configured yet; registering a database is the next step",
                        f"連線設定：{len(entries)} 本筆記本"
                        if entries
                        else "尚未設定筆記本資料庫；下一步請建立或設定資料庫",
                        None
                        if entries
                        else (
                            (
                                "For cloud, run glm cloud create <slug> --profile <profile> "
                                '--title "<title>". '
                                "For local, register the notebook, provide its configured password "
                                "and export the admin password, then run glm db bootstrap <slug> "
                                "--admin-user SYSTEM --admin-password-env GLM_ORACLE_PASSWORD "
                                'and glm db init <slug> --title "<title>".'
                            ),
                            (
                                "雲端請執行 glm cloud create <slug> --profile <profile> "
                                '--title "<title>"。'
                                "本機請先登記筆記本、依設定提供筆記本密碼並匯出管理員密碼，再執行 "
                                "glm db bootstrap <slug> --admin-user SYSTEM "
                                "--admin-password-env GLM_ORACLE_PASSWORD 與 "
                                'glm db init <slug> --title "<title>"。'
                            ),
                        ),
                    )
                if notebook and notebook not in entries:
                    self.add(
                        "config.notebook",
                        "failure",
                        "Requested notebook is not registered",
                        "指定的筆記本尚未登記",
                        (
                            "Use glm db list to find the notebook slug.",
                            "請以 glm db list 查看筆記本代稱。",
                        ),
                    )
                try:
                    discovered_migrations = await asyncio.to_thread(migrations.discover)
                except Exception:
                    # Keep a report (and the other checks) even with unreadable/invalid files.
                    discovered_migrations = None
                    self.add(
                        "database.schema",
                        "failure",
                        "Migration files could not be read or validated",
                        "無法讀取或驗證資料庫遷移檔案",
                        (
                            "Restore the installed migration files, then run glm doctor again.",
                            "請還原已安裝的資料庫遷移檔案，再執行 glm doctor。",
                        ),
                    )
                try:
                    handler_kinds = await asyncio.to_thread(lambda: tuple(discover()))
                except Exception:
                    handler_kinds = None
                    self.add(
                        "database.privileges",
                        "failure",
                        "Job handlers could not be discovered",
                        "無法探索工作處理常式",
                        (
                            "Check installed job handlers, then run glm doctor again.",
                            "請檢查已安裝的工作處理常式，再執行 glm doctor。",
                        ),
                    )
                for slug, config in entries.items():
                    if notebook and notebook != slug:
                        continue
                    if self.wallet(slug, config):
                        tasks.append(
                            asyncio.create_task(
                                self.database(slug, config, discovered_migrations, handler_kinds),
                                name=slug,
                            )
                        )
                target_notebooks = (
                    [notebook] if notebook and notebook in entries else list(entries.keys())
                )
                tasks.extend(
                    [
                        asyncio.create_task(
                            self.service(bool(entries), target_notebooks), name="service"
                        ),
                        asyncio.create_task(self.model_checks(models), name="models"),
                    ]
                )
                await asyncio.gather(*(asyncio.shield(task) for task in tasks))
                for info in await self.registry.duplicates():
                    if notebook and notebook != info.slug:
                        continue
                    if info.duplicate_of is not None:
                        self.add(
                            "database.duplicate",
                            "failure",
                            f"Notebook is already registered as {info.duplicate_of}",
                            f"此筆記本已登記為 {info.duplicate_of}",
                            (
                                "Remove the duplicate entry from databases.toml.",
                                "請從 databases.toml 移除重複的設定。",
                            ),
                            info.slug,
                            duplicate_of=info.duplicate_of,
                        )
                    elif info.notebook_id is not None:
                        self.add(
                            "database.duplicate",
                            "ok",
                            "Notebook ID is not registered under different connection settings",
                            "此筆記本 ID 未以不同連線設定重複登記",
                            nb=info.slug,
                        )
        except TimeoutError:
            unfinished = [t.get_name() for t in tasks if t.cancelled() or not t.done()] or [
                "doctor"
            ]
            for name in unfinished:
                self.add(
                    "deadline",
                    "failure",
                    f"{name}: total diagnostic deadline reached",
                    f"{name}：已達診斷總時間上限",
                    (
                        ("Check connectivity; run glm doctor --notebook <slug> for this database."),
                        "請檢查連線，並以 glm doctor --notebook <slug> 單獨檢查此資料庫。",
                    ),
                )
        finally:
            try:
                await cancel_tasks(tasks, log_failures=True)
            finally:
                if self._owns_registry:
                    await protected(self.registry.close())
        self.report.checks.sort(key=lambda c: (c.notebook or "", c.id))
        self.report.ok = all(c.status != "failure" for c in self.report.checks)
        self.report.duration_ms = round((time.monotonic() - started) * 1000, 1)
        return self.report


def _cell_width(char: str) -> int:
    if unicodedata.combining(char) or unicodedata.category(char) == "Cf":
        return 0
    return 2 if unicodedata.east_asian_width(char) in {"W", "F"} else 1


def _wrap_cells(text: str, width: int) -> list[str]:
    """Wrap by display cells, preferring spaces without requiring them in CJK text."""
    remaining = " ".join(text.split())
    lines: list[str] = []
    while remaining:
        cells = 0
        end = len(remaining)
        for index, char in enumerate(remaining):
            cells += _cell_width(char)
            if cells > width:
                end = index
                space = remaining.rfind(" ", 0, end + 1)
                if space > 0:
                    end = space
                break
        lines.append(remaining[:end].rstrip())
        remaining = remaining[end:].lstrip()
    return lines or [""]


def render(report: Report, language: str = "en") -> str:
    lines = []
    for check in report.checks:
        name = f"{check.notebook}/{check.id}" if check.notebook else check.id
        first, *rest = _wrap_cells(f"{name}: {check.message[language]}", 72)
        lines.append(f"{check.status.upper():7} {first}")
        lines.extend(f"        {line}" for line in rest)
        if check.action:
            lines.extend(f"        {line}" for line in _wrap_cells(check.action[language], 72))
    return "\n".join(lines)
