"""Model-facing tool schemas and the transport-independent notebook operations."""

import mimetypes
import os
import stat
from collections.abc import Awaitable, Callable
from contextlib import aclosing
from pathlib import Path
from typing import Any, Literal, Self

import anyio
from fastapi.encoders import jsonable_encoder
from pydantic import BaseModel, ConfigDict, Field, model_validator

from glm.answer.service import Answers
from glm.answer.types import MessageRequest
from glm.api.errors import APIError
from glm.db.sql import Connection, transaction
from glm.dto import AccessToken, Chunk, SourceCreate, SourceFilters, UTCDateTime
from glm.ingest import service as ingest
from glm.ingest.api_models import SourceView
from glm.ingest.settings import IngestSettings
from glm.llm.base import ModelError
from glm.mcp import answer, reads
from glm.mcp.auth import LOCAL, Access, NotebookUnavailable, Unavailable, explain
from glm.mcp.progress import Progress
from glm.mcp.reads import InvalidToolRequest as InvalidToolRequest
from glm.mcp.settings import MCPSettings
from glm.research import service as research
from glm.research.types import ResearchAsk, ResearchSend
from glm.retrieve.federated import FederatedSearchRequest, execute_federated_search
from glm.retrieve.types import SearchRequest
from glm.store import audit, ingestion
from glm.store import mcp as store


class Arguments(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Search(Arguments):
    query: str = Field(
        min_length=1,
        max_length=16000,
        description="Words or a question to find in notebook evidence; mixed zh/en is supported.",
    )
    k: int = Field(default=10, ge=1, le=100, description="Maximum number of ranked passages.")
    source_ids: list[str] | None = Field(
        default=None, max_length=500, description="Restrict search to these source IDs."
    )
    kinds: list[str] | None = Field(
        default=None,
        max_length=50,
        description="Restrict source kinds, for example note, text, url or file.",
    )
    include_derived: bool = Field(
        default=False,
        description="Include model-written context; it is never independent evidence.",
    )
    include_curated: bool = Field(
        default=True,
        description=(
            "Include approved derived sources (such as curated notes and synthesis "
            "documents). Set false with include_derived=false for original evidence only."
        ),
    )
    expand: bool = Field(
        default=False,
        description=(
            "Also search in the notebook's other language (Traditional Chinese or English). "
            "Costs one quick model call on the server, about a second. Useful when the "
            "question and the sources may be in different languages. The queries actually "
            "searched are returned."
        ),
    )


class ReadPassage(Arguments):
    source_id: str | None = Field(
        default=None, description="Source of the passage, from search or a citation."
    )
    version: int | None = Field(
        default=None, ge=1, description="Source version, from search or a citation."
    )
    start: int | None = Field(
        default=None, ge=0, description="Start of the range in Unicode code points."
    )
    end: int | None = Field(
        default=None, ge=1, description="End of the range (exclusive), in Unicode code points."
    )
    chunk_id: str | None = Field(
        default=None,
        description=(
            "Alternative to source_id/version/start/end: a passage id from an earlier "
            "result. Passage ids change when a source is reprocessed; do not keep them."
        ),
    )
    neighbors: int = Field(
        default=0,
        ge=0,
        le=5,
        description="Number of adjacent passages on each side in the same source version.",
    )


class SourceID(Arguments):
    source_id: str = Field(description="Source ID from list_sources, search, or add_source.")


class GetSource(Arguments):
    model_config = ConfigDict(
        json_schema_extra={
            "oneOf": [
                {
                    "required": ["source_id"],
                    "properties": {
                        "source_id": {"type": "string"},
                        "producer": False,
                        "doc_key": False,
                    },
                },
                {
                    "required": ["doc_key"],
                    "properties": {"doc_key": {"type": "string"}, "source_id": False},
                },
            ]
        }
    )
    source_id: str | None = Field(default=None, description="Source ID from search or a citation.")
    doc_key: str | None = Field(default=None, description="Case-sensitive publisher document key.")
    producer: str | None = Field(
        default=None, min_length=1, description="Producer to disambiguate doc_key."
    )

    @model_validator(mode="after")
    def one_identifier(self) -> Self:
        if self.source_id is not None and self.model_fields_set == {"source_id"}:
            return self
        if self.doc_key is not None and "source_id" not in self.model_fields_set:
            return self
        raise ValueError("Give source_id or doc_key with an optional producer")


VERSION_LIMIT = 20


class EvidenceVersion(BaseModel):
    version: int
    created_at: UTCDateTime
    content_sha256: str
    chars: int
    current: bool
    approved: bool


class Inspection(SourceView):
    versions: list[EvidenceVersion] = Field(max_length=VERSION_LIMIT)
    versions_truncated: bool


async def inspect_source(conn: Connection, args: GetSource) -> dict[str, Any]:
    ident = args.source_id
    if ident is None:
        assert args.doc_key is not None
        ident = await store.published_source(conn, args.doc_key, args.producer)
    detail = await ingestion.detail(conn, ident)
    current = detail["current_version"]
    history = (
        await store.version_history(conn, ident, current, VERSION_LIMIT + 1) if current else []
    )
    versions = [
        EvidenceVersion(
            **row,
            current=row["version"] == current,
            approved=detail["approved"] and row["version"] == current,
        )
        for row in history[:VERSION_LIMIT]
    ]
    return Inspection(
        **detail, versions=versions, versions_truncated=len(history) > VERSION_LIMIT
    ).model_dump(mode="json")


class ReadSource(SourceID):
    offset: int = Field(
        default=0, ge=0, description="Zero-based Unicode code-point offset, not UTF-16 units."
    )
    limit: int = Field(
        default=8000,
        ge=1,
        le=50000,
        description="Maximum code points to return; follow next_offset until null.",
    )
    version: int | None = Field(
        default=None,
        ge=1,
        description="Pin a version while paging; absent selects the current version.",
    )


class Ask(Arguments):
    question: str = Field(
        min_length=1, max_length=16000, description="Question to answer from notebook evidence."
    )
    thread_id: str | None = Field(
        default=None,
        description=(
            "Continue an existing thread; requires write scope. Omit for an unsaved answer."
        ),
    )
    model: str | None = Field(
        default=None, description="Configured model profile name; omit to use the notebook default."
    )
    context_mode: Literal["auto", "retrieval", "full"] = Field(
        default="auto",
        description=(
            "Choose automatic context, relevant passages, or the complete notebook within limits."
        ),
    )


class ListSources(Arguments):
    query: str | None = Field(
        default=None, max_length=1000, description="Case-insensitive title substring."
    )
    kind: str | None = Field(default=None, description="Filter by source kind.")
    status: Literal["pending", "processing", "ready", "failed"] | None = Field(
        default=None, description="Filter by processing state."
    )
    cursor: str | None = Field(
        default=None, description="Opaque next_cursor from the preceding page."
    )
    limit: int = Field(default=50, ge=1, le=200, description="Maximum sources in this page.")


class AddSource(Arguments):
    url: str | None = Field(
        default=None,
        max_length=4000,
        description="Public HTTP(S) URL; fetched asynchronously with SSRF checks.",
    )
    text: str | None = Field(
        default=None,
        max_length=1_000_000,
        description="Text or Markdown to ingest; title is required with text.",
    )
    title: str | None = Field(
        default=None, min_length=1, max_length=1000, description="Human-readable title."
    )
    provenance: Literal["original", "derived"] = Field(
        default="derived",
        description=(
            "Use derived for all model-authored text. Original only for unmodified "
            "human/source material. URLs and files retain original provenance by "
            "default."
        ),
    )


class LocalSource(AddSource):
    file_path: str | None = Field(
        default=None,
        description=(
            "Relative regular file beneath GLM_MCP_FILE_ROOT; no symlinks, absolute "
            "paths or traversal."
        ),
    )


class AddNote(Arguments):
    title: str = Field(min_length=1, max_length=1000, description="Title of the new note.")
    body: str = Field(
        min_length=1,
        max_length=1_000_000,
        description="Markdown note body. Model-authored notes are always derived.",
    )


DEFINITIONS: dict[str, tuple[type[Arguments], str, str]] = {
    "search": (
        Search,
        "read",
        (
            "Find ranked evidence before answering. Each passage names its source, version "
            "and Unicode code-point range: the stable handle to cite or to pass to "
            "read_passage for neighbors. Approved notes are included by default and are marked; "
            "other derived material is included only with include_derived."
        ),
    ),
    "read_passage": (
        ReadPassage,
        "read",
        (
            "Read the exact text of a source range (source_id, version, start, end) with "
            "optional neighboring passages. Quote only what you read; offsets are Unicode "
            "code points, and provenance identifies model-written context."
        ),
    ),
    "read_source": (
        ReadSource,
        "read",
        (
            "Read source text in pages of at most `limit` code points. Follow next_offset "
            "with the returned version; never assume a page is the whole source."
        ),
    ),
    "ask": (
        Ask,
        "read",
        (
            "Ask the notebook for a cited answer. [n] points to citation marker n with "
            "an exact quote and source range. Preserve the evidence level and gap. "
            "Progress is reported during generation; answers are unsaved unless "
            "thread_id is supplied."
        ),
    ),
    "list_sources": (
        ListSources,
        "read",
        (
            "Browse source metadata and processing states, with pagination. Follow "
            "next_cursor when present."
        ),
    ),
    "get_source": (
        GetSource,
        "read",
        (
            "Inspect metadata, publisher, ingestion and the latest 20 evidence versions. "
            "Give source_id or doc_key with an optional producer."
        ),
    ),
    "source_status": (
        SourceID,
        "read",
        (
            "Check processing state after adding a source; a worker must ingest it "
            "before search can find it."
        ),
    ),
    "add_source": (
        AddSource,
        "write",
        (
            "Queue exactly one URL or titled text as a source. Model-authored text must "
            "be derived. Returns source ID and processing state; use source_status "
            "later."
        ),
    ),
    "add_note": (
        AddNote,
        "write",
        (
            "Save model-authored Markdown as a derived note through ingestion. It "
            "cannot become independent evidence."
        ),
    ),
    "notebook_info": (
        Arguments,
        "read",
        (
            "Inspect title, description, source counts, allocated storage, configured "
            "models and last update."
        ),
    ),
}


def read_local(path: str, root: Path | None) -> tuple[bytes, str]:
    if root is None:
        raise InvalidToolRequest("Local file import is disabled; set GLM_MCP_FILE_ROOT explicitly")
    parts = path.split("/")
    if not path or path.startswith("/") or any(p in {"", ".", ".."} for p in parts) or "\\" in path:
        raise InvalidToolRequest("file_path must be a relative path beneath GLM_MCP_FILE_ROOT")
    descriptors = [os.open(root.expanduser(), os.O_RDONLY | os.O_DIRECTORY)]
    try:
        for part in parts[:-1]:
            descriptors.append(
                os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=descriptors[-1])
            )
        fd = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=descriptors[-1])
        descriptors.append(fd)
        size = IngestSettings().max_bytes
        details = os.fstat(fd)
        if not stat.S_ISREG(details.st_mode) or details.st_size > size:
            raise InvalidToolRequest("Import requires a regular file within the upload size limit")
        with os.fdopen(os.dup(fd), "rb") as stream:
            data = stream.read(size + 1)
        if len(data) > size:
            raise InvalidToolRequest("File exceeds upload size limit")
        return data, mimetypes.guess_type(parts[-1])[0] or "application/octet-stream"
    finally:
        for fd in reversed(descriptors):
            os.close(fd)


class Tools:
    def __init__(
        self,
        answers: Answers,
        access: dict[str, Access],
        *,
        stdio: bool = False,
        settings: MCPSettings | None = None,
        unavailable: dict[str, Unavailable] | None = None,
        unchecked: str | None = None,
        unchecked_count: int = 0,
        verified: dict[str, Access] | None = None,
        deadline: float | None = None,
        record_use: Callable[[str, AccessToken], None] | None = None,
    ) -> None:
        self.answers, self.registry, self.access = answers, answers.registry, access
        self.stdio, self.settings = stdio, settings or MCPSettings()
        # Notebooks the caller may see that cannot serve now, and a note on unchecked ones.
        self.unavailable, self.unchecked = unavailable or {}, unchecked
        self.unchecked_count = unchecked_count
        self.verified = verified if verified is not None else dict(access)
        self.deadline = deadline
        self._record_use = record_use

    async def require_ready(self, slug: str) -> None:
        # HTTP grants were checked for this request. Local sessions can span upgrades.
        if self.stdio:
            info = await self.registry.probe(slug, force=True)
            if info.state != "ready":
                config = (await self.registry.entries()).get(slug)
                raise NotebookUnavailable(explain(slug, info, config))

    def use(self, slug: str, access: Access | None = None, *, audit: bool = True) -> None:
        # Federated searches probe again and may reach a previously unavailable notebook.
        if audit:
            reads.used(slug)
        if self._record_use is None:
            return
        acc = access or self.access.get(slug) or self.verified.get(slug)
        if acc is not None and acc.token is not None:
            self._record_use(slug, acc.token)

    def reject_publishers(self) -> None:
        if any(
            "ingest" in access.scopes for access in (*self.access.values(), *self.verified.values())
        ):
            raise APIError(
                403, "insufficient_scope", "Publisher credentials require the publish API"
            )

    async def ask_notebooks(self, data: dict[str, Any]) -> dict[str, Any]:
        self.reject_publishers()
        # The global HTTP survey keeps owner grants for configured, offline
        # books too. Local stdio has owner read access even in read-only mode.
        readable: dict[str, str | None] = {
            slug: acc.token.id
            for slug, acc in self.verified.items()
            if "read" in acc.scopes and acc.token is not None
        }
        privileged = bool(self.verified) and all(
            "read" in acc.scopes
            and acc.token is None
            and (acc.actor == "user:owner" or (self.stdio and acc.actor == LOCAL.actor))
            for acc in self.verified.values()
        )
        if not privileged and not readable:
            raise APIError(403, "insufficient_scope", "Access token requires the read scope")
        request = ResearchAsk.model_validate(data)
        prepared = await research.prepare(
            self.answers,
            ResearchSend(
                content=request.question, model=request.model, selection=request.selection()
            ),
            readable=None if privileged else readable,
            unchecked=0 if privileged else self.unchecked_count,
            deadline=self.deadline,
            on_search=self.use,
        )
        return (await research.answer(self.answers, prepared)).model_dump(mode="json")

    async def search_notebooks(self, data: dict[str, Any]) -> dict[str, Any]:
        self.reject_publishers()
        readable = {slug: acc for slug, acc in self.verified.items() if "read" in acc.scopes}
        privileged = any(acc.actor == "user:owner" for acc in self.verified.values())
        if not privileged and not readable and self.verified:
            raise APIError(403, "insufficient_scope", "Access token requires the read scope")
        req = FederatedSearchRequest.model_validate(data)
        res = await execute_federated_search(
            self.answers,
            req,
            readable_slugs=readable.keys(),
            unchecked=self.unchecked_count,
            deadline=self.deadline,
            on_search=self.use,
        )
        return jsonable_encoder(res)

    async def read_source(self, slug: str, args: ReadSource) -> dict[str, Any]:
        async with reads.connection(self.registry, slug) as conn:
            row = await store.read_text(
                conn, args.source_id, args.version, args.offset, args.offset + args.limit
            )
        total = row["char_count"]
        if args.offset > total:
            raise InvalidToolRequest("offset is outside the source; start at 0")
        end = min(total, args.offset + args.limit)
        return {
            "source_id": row["source_id"],
            "title": row["title"],
            "provenance": row["provenance"],
            "approved": bool(row["approved"]),
            "version": row["version"],
            "content_sha256": row["content_sha256"],
            "char_start": args.offset,
            "char_end": end,
            "total_chars": total,
            "text": row["text"],
            "next_offset": end if end < total else None,
        }

    async def read_passage(self, slug: str, args: ReadPassage) -> dict[str, Any]:
        def passage(row: dict[str, Any], digest: str) -> dict[str, Any]:
            chunk = Chunk.model_validate(row)
            return {
                **chunk.model_dump(exclude={"text_content"}),
                "text": chunk.text_content,
                "content_sha256": digest,
                "chunk_id": chunk.id,
            }

        async with reads.connection(self.registry, slug) as conn:
            if args.chunk_id is not None:
                found = await store.passages_by_id(conn, args.chunk_id, args.neighbors)
                if not found:
                    raise KeyError(args.chunk_id)
                target = next(c for c in found if c["id"] == args.chunk_id)
                return {
                    "source_id": target["source_id"],
                    "version": target["version"],
                    "content_sha256": target["content_sha256"],
                    "start": target["char_start"],
                    "end": target["char_end"],
                    "text": target["text_content"],
                    "passages": [passage(c, c["content_sha256"]) for c in found],
                }
            if None in (args.source_id, args.version, args.start, args.end):
                raise InvalidToolRequest("Give source_id, version, start and end (or a chunk_id)")
            assert args.source_id and args.version and args.end is not None
            start = args.start or 0
            if args.end <= start:
                raise InvalidToolRequest("end must be greater than start")
            if args.end - start > 50_000:
                raise InvalidToolRequest(
                    "Range exceeds 50000 code points; use read_source to page it"
                )
            row = await store.read_text(conn, args.source_id, args.version, start, args.end)
            if args.end > row["char_count"]:
                raise InvalidToolRequest("Character range is outside the source version")
            found = await store.passages_in_range(
                conn, args.source_id, args.version, start, args.end, args.neighbors
            )
        return {
            "source_id": args.source_id,
            "title": row["title"],
            "provenance": row["provenance"],
            "approved": bool(row["approved"]),
            "version": args.version,
            "start": start,
            "end": args.end,
            "text": row["text"],
            "content_sha256": row["content_sha256"],
            "passages": [passage(r, row["content_sha256"]) for r in found],
        }

    async def ask(
        self,
        slug: str,
        args: Ask,
        access: Access,
        client: str,
        progress: Callable[[str], Awaitable[None]],
    ) -> dict[str, Any]:
        prepared = await answer.prepare(
            self.answers,
            slug,
            MessageRequest(content=args.question, model=args.model, context_mode=args.context_mode),
            access,
            thread_id=args.thread_id,
            client=client,
        )
        reporter = Progress(
            progress, self.answers.chinese(args.question), self.settings.mcp_progress_interval
        )
        result = None
        async with aclosing(answer.run(self.answers, prepared)) as events:
            async for event in events:
                if event is None or event.name == "delta":
                    await reporter.tick()
                elif event.name == "progress":
                    await reporter.stage(str(event.data["stage"]))
                elif event.name == "message.completed":
                    result = event.data["message"]
                elif event.name == "error":
                    raise APIError(event.data["status"], event.data["code"], event.data["detail"])
        if result is None:
            raise ModelError("answer_incomplete", "The answer ended without a result; retry.")
        return {
            "answer": result["content"],
            "citations": result["citations"],
            "evidence": result["evidence"],
            **({"support": result["support"]} if result.get("support") is not None else {}),
            "gap": result["gap"],
            "provenance": "derived",
            "thread_id": args.thread_id,
        }

    async def call(
        self,
        name: str,
        slug: str,
        data: dict[str, Any],
        client: str,
        progress: Callable[[str], Awaitable[None]],
    ) -> dict[str, Any]:
        self.reject_publishers()
        definition, scope, _ = DEFINITIONS[name]
        access = self.access[slug]
        access.require(scope)
        if name == "add_source" and self.stdio:
            definition = LocalSource
        if name == "ask" and data.get("thread_id"):
            access.require("write")
        await self.require_ready(slug)
        self.use(slug, access)
        args = definition.model_validate(data)
        if isinstance(args, Search):
            result = await self.answers.search(slug, SearchRequest(**args.model_dump()))
            return {
                "query": result.query,
                "queries": result.queries,
                "planning": result.planning,
                "passages": [
                    {
                        **h.chunk.model_dump(),
                        "chunk_id": h.chunk.id,
                        "content_sha256": h._version_sha256,
                        "source_title": h.source.title,
                        "provenance": h.source.provenance,
                        "approved": h.source.approved,
                        "kind": h.source.kind,
                        "score": h.score,
                    }
                    for h in result.hits
                ],
                "timing_ms": result.timing_ms,
            }
        if isinstance(args, ReadSource):
            return await self.read_source(slug, args)
        if isinstance(args, ReadPassage):
            return await self.read_passage(slug, args)
        if isinstance(args, Ask):
            return await self.ask(slug, args, access, client, progress)
        if isinstance(args, (AddSource, AddNote)):
            data_bytes = None
            if isinstance(args, AddNote):
                value = SourceCreate(
                    kind="note", title=args.title, provenance="derived", media_type="text/markdown"
                )
                data_bytes = args.body.encode()
            else:
                file_path = args.file_path if isinstance(args, LocalSource) else None
                if sum(x is not None for x in (args.url, args.text, file_path)) != 1:
                    raise InvalidToolRequest("Supply exactly one of url, text or local file_path")
                if args.text is not None and not args.title:
                    raise InvalidToolRequest("Text sources require a title")
                provenance = args.provenance
                if "provenance" not in args.model_fields_set and args.text is None:
                    provenance = "original"
                value = SourceCreate(
                    kind="url" if args.url else "text",
                    title=args.title,
                    origin_uri=args.url,
                    provenance=provenance,
                    media_type="text/markdown" if args.text is not None else None,
                )
                if args.text is not None:
                    data_bytes = args.text.encode()
                if file_path:
                    data_bytes, media = await anyio.to_thread.run_sync(
                        read_local, file_path, self.settings.mcp_file_root
                    )
                    value.kind, value.media_type = "file", media
                    value.title = value.title or Path(file_path).name
                    value.metadata = {"filename": Path(file_path).name}
            value.created_by = access.actor
            async with self.registry.connection(slug) as conn, transaction(conn):
                created = await ingest.create(conn, value, data_bytes)
                source = created["source"]
                await audit.append(
                    conn,
                    access.actor,
                    f"mcp.{name}",
                    target_kind="source",
                    target_id=source["id"],
                    detail={
                        "token_name": access.name,
                        "client_name": client[:200],
                        "duplicate": created["duplicate"],
                    },
                )
            return jsonable_encoder(
                {
                    "source_id": source["id"],
                    "status": source["status"],
                    "provenance": source["provenance"],
                    **created,
                }
            )
        async with reads.connection(self.registry, slug) as conn:
            if isinstance(args, GetSource):
                return await inspect_source(conn, args)
            if isinstance(args, SourceID):
                return jsonable_encoder(await ingestion.detail(conn, args.source_id))
            if isinstance(args, ListSources):
                return jsonable_encoder(
                    await ingestion.listing(
                        conn,
                        SourceFilters(kind=args.kind, status=args.status),
                        args.query,
                        args.limit,
                        args.cursor,
                    )
                )
            result = await store.info(conn)
        listing = await self.answers.profiles.listing()
        return jsonable_encoder({**result, "models": listing.model_dump(), "notebook": slug})
