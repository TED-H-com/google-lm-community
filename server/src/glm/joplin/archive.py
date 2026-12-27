"""Bounded JEX/RAW import without extracting untrusted archive names to disk."""

import hashlib
import io
import tarfile
import tempfile
from contextlib import contextmanager
from pathlib import Path, PurePosixPath
from typing import IO, Any, BinaryIO, cast
from uuid import uuid4

from glm.config import Settings
from glm.db.registry import DatabaseRegistry
from glm.db.sql import transaction
from glm.dto import JsonObject, ScheduleSpec
from glm.ingest.settings import IngestSettings
from glm.joplin.format import ID, Item, iso, parse, serialize
from glm.joplin.io import spool
from glm.joplin.projection import Graph, project, skip_reason
from glm.joplin.settings import JoplinSettings
from glm.joplin.writeback import timestamp
from glm.store import blobs, notebook, schedules
from glm.store import joplin as store


def archive_name(name: str) -> str:
    while name.startswith("./"):
        name = name[2:]
    parts = PurePosixPath(name).parts
    if (
        not name
        or name.startswith("/")
        or "\\" in name
        or any(p in {".", ".."} for p in parts)
        or any(ord(c) < 32 for c in name)
        or len(name.encode()) > 1024
    ):
        raise ValueError("Unsafe archive entry path")
    if len(parts) > 2 or (len(parts) == 2 and parts[0] != "resources"):
        raise ValueError("Archive entry must be an item or a resources file")
    return str(PurePosixPath(name))


@contextmanager
def stage(source: Path | BinaryIO):
    settings = JoplinSettings()
    max_bytes = IngestSettings().max_bytes
    directory = Settings().spool_dir.expanduser()
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)

    class BoundedTarInfo(tarfile.TarInfo):
        headers_seen = 0
        declared_bytes = 0

        def _proc_member(self, archive: tarfile.TarFile):
            # Inspect the header before tarfile reads PAX metadata or sparse maps.
            # Nothing is extracted using archive-controlled filesystem paths.
            type(self).headers_seen += 1
            type(self).declared_bytes += self.size
            if (
                self.size < 0
                or self.size > max_bytes
                or self.headers_seen > settings.joplin_import_entries
                or self.declared_bytes > settings.joplin_import_mb * 1024 * 1024
            ):
                raise ValueError("Archive exceeds configured size or entry limit")
            if self.type in {tarfile.XHDTYPE, tarfile.XGLTYPE}:
                if self.size > 65536:
                    raise ValueError("Archive extended header is too large")
            elif not (self.isfile() or self.isdir()) or self.issparse():
                raise ValueError("Archive links, devices and sparse files are forbidden")
            # CPython 3.12 implements this hook; its typing stub omits private members.
            return cast(Any, super())._proc_member(archive)

    with tempfile.TemporaryDirectory(dir=directory) as temp:
        files: dict[str, Path] = {}
        total = 0

        def copy(name: str, stream: IO[bytes], size: int) -> None:
            nonlocal total
            name = archive_name(name)
            if name in files:
                raise ValueError("Duplicate archive entry")
            total += size
            if (
                size > max_bytes
                or total > settings.joplin_import_mb * 1024 * 1024
                or len(files) >= settings.joplin_import_entries
            ):
                raise ValueError("Archive exceeds configured size or entry limit")
            target = Path(temp) / str(len(files))
            with target.open("wb") as output:
                remaining = size
                while remaining:
                    part = stream.read(min(1024 * 1024, remaining))
                    if not part:
                        raise ValueError("Truncated archive entry")
                    output.write(part)
                    remaining -= len(part)
            files[name] = target

        if isinstance(source, Path) and source.is_dir():
            root = source.resolve()
            for entry in sorted(root.rglob("*")):
                if entry.is_symlink():
                    raise ValueError("RAW exports cannot contain symbolic links")
                relative = entry.relative_to(root).as_posix()
                archive_name(relative)
                if entry.is_dir():
                    if relative != "resources":
                        raise ValueError("Unexpected RAW directory")
                    continue
                if not entry.is_file():
                    raise ValueError("RAW export contains a special file")
                with entry.open("rb") as stream:
                    copy(relative, stream, entry.stat().st_size)
        else:
            opened = (
                tarfile.open(name=str(source), mode="r|*", tarinfo=BoundedTarInfo)
                if isinstance(source, Path)
                else tarfile.open(fileobj=source, mode="r|*", tarinfo=BoundedTarInfo)
            )
            with opened as archive:
                for member in archive:
                    if member.name in {".", "./"} and member.isdir():
                        continue
                    name = archive_name(member.name)
                    if member.isdir() and name == "resources":
                        continue
                    if not member.isfile():
                        raise ValueError(
                            "JEX entries must be regular files; links/devices are forbidden"
                        )
                    stream = archive.extractfile(member)
                    assert stream is not None
                    with stream:
                        copy(name, stream, member.size)
        # Validate every item before any database mutation.
        for name, file in files.items():
            if "/" not in name and name.endswith(".md"):
                parse(file.read_bytes(), name)
        yield files


async def import_archive(
    reg: DatabaseRegistry,
    slug: str,
    source: Path | BinaryIO,
    *,
    folders: list[str] | None = None,
    dry_run: bool = False,
) -> JsonObject:
    summary: JsonObject = {
        "imported": 0,
        "unchanged": 0,
        "skipped": {},
        "items": [],
        "dry_run": dry_run,
    }
    with stage(source) as files:
        graph_rows = []
        items: list[tuple[str, Path, int]] = []
        resources = {
            Path(name).name.split(".", 1)[0]: file
            for name, file in files.items()
            if name.startswith("resources/")
        }
        for name, file in files.items():
            if "/" not in name and name.endswith(".md"):
                item = parse(file.read_bytes(), name)
                items.append((name, file, item.type))
                if item.type in {2, 4, 5, 6}:
                    graph_rows.append({"item_id": item.id, "item_data": item.dump(), "deleted": 0})
        graph = Graph(graph_rows)
        async with reg.connection(slug) as conn:
            nb = await notebook.get(conn)
            excluded = nb.settings.get("joplin_excluded_folders", []) if nb else []
        allowed_resources: set[str] = set()
        if folders:
            import re

            for name, file, kind in items:
                if kind == 1:
                    item = parse(file.read_bytes(), name)
                    path, _ = graph.folder(item.props.get("parent_id", ""))
                    if any(path == f or path.startswith(f + "/") for f in folders):
                        allowed_resources.update(re.findall(r":/([a-fA-F0-9]{32})", item.body))
        # Dependencies first; unlike DAV, this catalogue never enters the sync file listing.
        for name, file, kind in sorted(items, key=lambda entry: entry[2] == 1):
            raw = file.read_bytes()
            item = parse(raw, name)
            path, _ = graph.folder(item.props.get("parent_id", ""))
            reason = skip_reason(item, False, graph, excluded, False)
            if folders and (
                (kind == 1 and not any(path == f or path.startswith(f + "/") for f in folders))
                or (kind == 4 and item.id not in allowed_resources)
            ):
                reason = "folder_filter"
            if reason and reason != "metadata":
                summary["skipped"][reason] = summary["skipped"].get(reason, 0) + 1
                summary["items"].append({"id": item.id, "reason": reason})
                # Re-imported trash/encryption must withdraw a previously imported source too.
                if dry_run or reason == "folder_filter":
                    continue
            sha = hashlib.sha256(raw).hexdigest()
            resource_digest = None
            if kind == 4 and item.id in resources:
                with resources[item.id].open("rb") as attachment:
                    resource_digest = hashlib.file_digest(attachment, "sha256").hexdigest()
            async with reg.connection(slug) as conn, transaction(conn):
                await store.state(conn, lock=True)
                existing = await store.catalog_item(conn, item.id)
                if existing and existing["origin"] == "sync":
                    outcome = "sync_owned"
                elif (
                    existing
                    and existing["item_sha"] == sha
                    and not existing["dirty"]
                    and (resource_digest is None or existing["resource_sha"] == resource_digest)
                ):
                    outcome = "unchanged"
                elif dry_run:
                    outcome = "imported" if kind in {1, 4} and not reason else reason or "metadata"
                else:
                    resource_sha = None
                    if kind == 4 and item.id in resources:

                        async def parts(resource_path: Path = resources[item.id]):
                            with resource_path.open("rb") as attachment:
                                while part := attachment.read(1024 * 1024):
                                    yield part

                        resource_sha = (
                            await blobs.put(conn, parts(), item.props.get("mime"))
                        ).sha256
                    await store.catalog_put(
                        conn, item, sha, "joplin:import", origin="import", resource_sha=resource_sha
                    )
                    row = await store.catalog_item(conn, item.id)
                    assert row is not None
                    outcome = await project(conn, row, graph, excluded, False)
                if outcome in {"imported", "unchanged"}:
                    summary[outcome] += 1
                elif not reason:
                    summary["skipped"][outcome] = summary["skipped"].get(outcome, 0) + 1
        # Folder/tag changes can affect existing imported notes not present in a partial export.
        if not dry_run:
            async with reg.connection(slug) as conn, transaction(conn):
                await store.enqueue_projection(conn)
                await schedules.upsert(
                    conn,
                    "joplin.scan",
                    "joplin.scan",
                    ScheduleSpec(interval_seconds=JoplinSettings().joplin_scan_seconds),
                    preserve_due=True,
                )
    return summary


async def export_archive(reg: DatabaseRegistry, slug: str, destination: BinaryIO) -> int:
    stamp = iso(timestamp())
    parent, derived = uuid4().hex, uuid4().hex
    count = 0
    with tarfile.open(fileobj=destination, mode="w|") as archive:

        def add(name: str, data: bytes) -> None:
            entry = tarfile.TarInfo(name)
            entry.size, entry.mode = len(data), 0o600
            archive.addfile(entry, io.BytesIO(data))

        for ident, title, parent_id in (
            (parent, "google-lm", ""),
            (derived, "Derived · 衍生筆記", parent),
        ):
            add(
                f"{ident}.md",
                serialize(
                    ident,
                    2,
                    title,
                    parent_id=parent_id,
                    created_time=stamp,
                    updated_time=stamp,
                    user_created_time=stamp,
                    user_updated_time=stamp,
                ),
            )
        async with reg.connection(slug) as conn:
            notes = await store.export_sources(conn)
        referenced: set[str] = set()
        for note in notes:
            async with reg.connection(slug) as conn:
                body = await store.source_text(conn, note["id"])
                if note["current_version"] is None:
                    link = await store.source_link(conn, note["id"])
                    if link and link["ingest_sha"]:
                        body = (await blobs.get(conn, link["ingest_sha"]) or b"").decode()
                from glm.archive.links import markdown

                body = await markdown(conn, body, slug)
            import re

            referenced.update(re.findall(r":/([a-fA-F0-9]{32})", body))
            ident = note["item_id"] or uuid4().hex
            import json

            add(
                f"{ident}.md",
                serialize(
                    ident,
                    1,
                    note["title"] or "",
                    body,
                    parent_id=derived if note["provenance"] == "derived" else parent,
                    created_time=stamp,
                    updated_time=stamp,
                    user_created_time=stamp,
                    user_updated_time=stamp,
                    source_application="org.google-lm",
                    source_url=note["origin_uri"] or "",
                    markup_language=2 if note["media_type"] == "text/html" else 1,
                    user_data=json.dumps(
                        {
                            "org.google-lm": {
                                "provenance": {"v": note["provenance"], "t": timestamp()}
                            }
                        }
                    ),
                ),
            )
            count += 1
        for ident in sorted(referenced):
            if not ID.fullmatch(ident):
                continue
            async with reg.connection(slug) as conn:
                row = await store.catalog_item(conn, ident)
                if not row or not row["resource_sha"] or row["deleted"]:
                    continue
                item = Item(**row["item_data"])
                if item.unreadable:
                    continue
                ext = item.props.get("file_extension", "")
                if not ext.isalnum():
                    ext = "bin"
                with spool() as content:
                    async for part in blobs.stream(conn, row["resource_sha"]):
                        content.write(part)
                    size = content.tell()
                    content.seek(0)
                    entry = tarfile.TarInfo(f"resources/{ident}.{ext}")
                    entry.size = size
                    archive.addfile(entry, content)
                props = {k: v for k, v in item.props.items() if k not in {"id", "type_"}}
                props.update(is_shared="0", share_id="", size=str(size))
                add(f"{ident}.md", serialize(ident, 4, item.title, **props))
    return count
