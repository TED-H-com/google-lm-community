#!/usr/bin/env python3
"""One-way folder import via rclone and the notebook's ingest-only publisher API."""

import argparse
import hashlib
import json
import os
import re
import stat
import subprocess
import sys
import threading
import time
import unicodedata
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx

MIB = 1024 * 1024
MAX_FILE = 20 * MIB
MAX_FILES = 100
OFFICE = "application/vnd.openxmlformats-officedocument."
TYPES = {
    ".md": "text/markdown",
    ".markdown": "text/markdown",
    ".txt": "text/plain",
    ".pdf": "application/pdf",
    ".epub": "application/epub+zip",
    ".html": "text/html",
    ".htm": "text/html",
    ".csv": "text/csv",
    ".tsv": "text/tab-separated-values",
    ".docx": OFFICE + "wordprocessingml.document",
    ".pptx": OFFICE + "presentationml.presentation",
    ".xlsx": OFFICE + "spreadsheetml.sheet",
}


class Refused(Exception):
    """Safe, fixed diagnostics only. Never forward remote errors or credential values."""


def unsafe(value: str) -> bool:
    return "\\" in value or any(unicodedata.category(c).startswith("C") for c in value)


def folder_id(folder: str) -> str:
    if not folder.strip() or unsafe(folder):
        raise Refused("Invalid folder / 資料夾無效")
    if ":" in folder:
        # rclone also accepts inline connection/configuration strings. Reject those.
        name, _, prefix = folder.rstrip("/").partition(":")
        if (
            not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}", name)
            or ":" in prefix
            or prefix.startswith("//")
            or any(x in ("", ".", "..") for x in prefix.lstrip("/").split("/"))
        ):
            raise Refused("Use a configured remote and subfolder / 請指定已設定的遠端及子資料夾")
        return name + ":" + prefix
    path = Path(folder).expanduser().resolve(strict=True)
    if not path.is_dir() or path == path.parent:
        raise Refused("Select a dedicated directory / 請指定專用資料夾")
    return str(path)


def read_rclone(folder: str, filename: str | None = None) -> bytes:
    limit = MAX_FILE if filename else 2 * MIB
    action = ["lsjson", "--files-only", "--no-mimetype", "--no-modtime"]
    if filename:
        # A literal allowlist avoids globs and prevents cat from walking a directory
        # substituted for a file between listing and download.
        action = ["cat", "--files-from-raw", "-"]
    command = [
        "rclone",
        *action,
        "--max-depth",
        "1",
        "--drive-skip-shortcuts",
        "--drive-export-formats",
        "docx,xlsx,pptx",
        "--copy-links=false",
        "--links=false",
        "--no-unicode-normalization",
        "--ignore-case=false",
        "--ask-password=false",
        "--retries",
        "1",
        "--",
        folder,
    ]
    # The quickstart subprocess environment can contain server credentials.
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GLM_")}
    with subprocess.Popen(
        command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=env
    ) as child:
        assert child.stdout and child.stdin
        timer = threading.Timer(180, child.kill)
        timer.start()
        try:
            if filename:
                child.stdin.write((filename + "\n").encode())
            child.stdin.close()
            data = child.stdout.read(limit + 1)
            if len(data) > limit:
                raise Refused("File or listing too large / 檔案或清單過大")
            if child.wait() or not data:
                raise Refused("rclone read failed or file empty / rclone 讀取失敗或檔案為空")
            return data
        finally:
            timer.cancel()
            if child.poll() is None:
                child.kill()


def select(folder: str, names: list[str]) -> dict[str, int]:
    found: dict[str, int] = {}
    for item in json.loads(read_rclone(folder)):
        name = item["Path"]
        if names and name not in names:
            continue
        if name.startswith(".") or Path(name).suffix.lower() not in TYPES:
            continue
        if (
            unsafe(name)
            or "/" in name
            or ":" in name
            or name.strip() != name
            or len(name.encode()) > 1000
            or name in found
            or name != item["Name"]
        ):
            raise Refused("Duplicate or unsafe filename / 檔名重複或不安全")
        size = item["Size"]
        # Cloud-native documents can have unknown size until exported.
        if size > MAX_FILE or size == 0 or size < -1:
            raise Refused("Expected nonempty files up to 20 MiB / 限 20 MiB 內的非空檔案")
        found[name] = size
    if not found or set(names) - found.keys():
        raise Refused("Missing or unsupported selection / 找不到指定檔案或格式不支援")
    if len(found) > MAX_FILES:
        raise Refused("Select at most 100 files / 每次最多選取 100 個檔案")
    return found


def read_token(path: Path) -> str:
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as token:
        info = os.fstat(token.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077 or info.st_uid != os.getuid():
            raise Refused("Use an owner-only token file / 權杖檔須僅限本人存取")
        value = json.loads(token.read(16384))["token"]
    if not re.fullmatch(r"glmi_[A-Za-z0-9_-]{64}", value):
        raise Refused("Use an ingest-only token / 請用僅限匯入的權杖")
    return value


def endpoint(url: str, notebook: str) -> str:
    parsed = urlsplit(url)
    if (
        not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,127}", notebook)
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
        or parsed.path not in ("", "/")
        or unsafe(url)
        or (
            parsed.scheme != "https"
            and not (parsed.scheme == "http" and parsed.hostname in {"127.0.0.1", "::1"})
        )
    ):
        raise Refused("Use HTTPS or loopback HTTP / 請用 HTTPS 或本機回送位址")
    return url.rstrip("/") + f"/api/v1/notebooks/{notebook}/publish/"


def inventory(client: httpx.Client) -> dict[str, dict[str, Any]]:
    # Re-read the entire producer on every run, including after a restore.
    result: dict[str, dict[str, Any]] = {}
    params = {"limit": "500"}
    for _ in range(200):
        page = client.get("documents", params=params).raise_for_status().json()
        for row in page["items"]:
            result[row["doc_key"]] = row
        if page["next_cursor"] is None:
            return result
        params["cursor"] = page["next_cursor"]
    raise Refused("Producer inventory incomplete / 無法取得完整的發布者清單")


def wait_ready(client: httpx.Client, receipt: str) -> None:
    if not re.fullmatch(r"[A-Z0-9]{26}", receipt):
        raise Refused("Invalid receipt / 收據無效")
    end = time.monotonic() + 300
    while time.monotonic() < end:
        state = client.get(f"receipts/{receipt}").raise_for_status().json()["state"]
        if state == "ready":
            return
        if state not in {"queued", "processing"}:
            raise Refused("Ingestion failed, check Activity / 匯入失敗，請查看活動紀錄")
        time.sleep(1)
    raise Refused("Receipt still pending, check the worker / 仍在等待，請檢查背景工作程序")


def publish(client: httpx.Client, folder: str, files: dict[str, int], provenance: str) -> None:
    previous = inventory(client)
    location = hashlib.sha256(folder.encode()).hexdigest()
    for name, size in files.items():
        key = "folder-" + hashlib.sha256((folder + "\0" + name).encode()).hexdigest()
        current = previous.get(key, {})
        if current.get("owner_changed") or current.get("state") in {"retracted", "blocked"}:
            raise Refused("Owner hold or retraction / 擁有者已接管或撤回")
        if current.get("state") in {"queued", "processing"}:
            wait_ready(client, current["receipt"])
        payload = read_rclone(folder, name)
        if size >= 0 and len(payload) != size:
            raise Refused("File changed during download / 下載途中檔案已變動")
        media = TYPES[Path(name).suffix.lower()]
        declaration = {
            "title": name,
            "media_type": media,
            "provenance": provenance,
            "expected_version": current.get("version"),
            "producer_metadata": {"connector": "rclone", "folder_sha256": location},
        }
        response = (
            client.put(
                f"documents/{key}",
                files={
                    "document": (
                        None,
                        json.dumps(declaration, ensure_ascii=False).encode(),
                        "application/json",
                    ),
                    "file": ("source", payload, media),
                },
            )
            .raise_for_status()
            .json()
        )
        wait_ready(client, response["receipt"])
        print(
            json.dumps(
                {"file": name, "state": "ready", "revision": response["version"]},
                ensure_ascii=False,
            ),
            flush=True,
        )


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Preview or import a folder / 預覽或匯入資料夾", allow_abbrev=False
    )
    parser.add_argument("notebook")
    parser.add_argument("folder", help="Local directory or named remote, e.g. gdrive:Research")
    parser.add_argument("--provenance", choices=["original", "derived"], required=True)
    selection = parser.add_mutually_exclusive_group()
    selection.add_argument("--file", action="append", default=[], help="Exact filename, repeatable")
    selection.add_argument("--all", action="store_true", help="Select all supported files here")
    parser.add_argument("--url", default="http://127.0.0.1:18880")
    parser.add_argument("--apply", action="store_true", help="Publish and wait for ingestion")
    parser.add_argument("--token-file", type=Path, help="Private JSON from glm token create")
    args = parser.parse_args()
    if args.apply and not (args.token_file and (args.file or args.all)):
        parser.error("--apply requires --token-file and either --file or --all")
    try:
        base = endpoint(args.url, args.notebook)
        folder = folder_id(args.folder)
        files = select(folder, args.file)
        if not args.apply:
            print(json.dumps({"preview": files, "provenance": args.provenance}, ensure_ascii=False))
            return 0
        headers = {"Authorization": "Bearer " + read_token(args.token_file)}
        with httpx.Client(
            base_url=base, headers=headers, timeout=90, trust_env=False, follow_redirects=False
        ) as client:
            publish(client, folder, files, args.provenance)
        return 0
    except Refused as exc:
        print(exc, file=sys.stderr)
    except httpx.HTTPStatusError as exc:
        print(f"Publisher HTTP {exc.response.status_code} / 發布服務拒絕請求", file=sys.stderr)
    except (httpx.HTTPError, OSError, ValueError, KeyError, TypeError):
        print(
            "Check input, rclone, token file and server / 請檢查輸入、rclone、權杖與服務",
            file=sys.stderr,
        )
    return 1


if __name__ == "__main__":
    sys.exit(main())
