"""One request-local read record per participating notebook, across both transports."""

import logging
import re
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager, nullcontext
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

import anyio
from pydantic import ValidationError

from glm.api.errors import APIError
from glm.api.problems import public_problem
from glm.auth.grants import db_identity
from glm.db.registry import DatabaseRegistry
from glm.db.sql import Connection, transaction
from glm.store import read_audit

if TYPE_CHECKING:
    from glm.mcp.tools import Tools

logger = logging.getLogger(__name__)


def traceparent(value: object) -> str | None:
    if not isinstance(value, str) or not re.fullmatch(
        r"[0-9a-f]{2}-[0-9a-f]{32}-[0-9a-f]{16}-[0-9a-f]{2}", value
    ):
        return None
    version, trace, parent, _ = value.split("-")
    return None if version == "ff" or trace == "0" * 32 or parent == "0" * 16 else value


class InvalidToolRequest(ValueError):
    """A tool-specific argument error before the requested operation can run."""


def failure(exc: Exception) -> dict[str, str]:
    if isinstance(exc, (InvalidToolRequest, ValidationError)):
        exc = APIError(400, "invalid_request", "Invalid tool request / 工具請求無效")
    problem = public_problem(exc)
    code = "operation_failed" if problem.code == "internal_error" else problem.code
    return {"error": code, "detail": problem.detail}


@dataclass
class Read:
    stack: AsyncExitStack
    sources: dict[str, list[str]] = field(default_factory=dict)
    errors: dict[str, str] = field(default_factory=dict)
    held: Connection | None = None

    async def write(
        self,
        tools: "Tools",
        name: str,
        surface: str,
        client: str,
        protocol_version: str | None,
        traceparent: str | None,
        error: str | None,
    ) -> None:
        # Two slugs can refer to the same database. Keep their IDs in one record.
        entries = await tools.registry.entries() if len(self.sources) > 1 else {}
        targets: dict[tuple[str, str], str] = {}
        for slug, ids in self.sources.items():
            target = targets.setdefault(db_identity(slug, entries.get(slug)), slug)
            if target != slug:
                self.sources[target].extend(ids)

        failed = False
        for slug in targets.values():
            access = tools.access.get(slug) or tools.verified.get(slug)
            checkout = (
                nullcontext(self.held) if self.held is not None else tools.registry.connection(slug)
            )
            try:
                async with checkout as conn, transaction(conn):
                    await read_audit.append(
                        conn,
                        token=access.token if access else None,
                        surface=surface,
                        operation=name,
                        client=client,
                        protocol_version=protocol_version,
                        traceparent=traceparent,
                        days=tools.settings.read_audit_days,
                        outcome=error or self.errors.get(slug, "ok"),
                        source_ids=[] if error else self.sources[slug],
                    )
            except Exception as exc:
                # Still record the read in every other participating database.
                logger.error("MCP read audit failed (%s)", type(exc).__name__)
                failed = True
        if failed:
            raise RuntimeError("operation_failed")

    def returned(self, name: str, value: dict[str, Any]) -> None:
        """Only project known result fields, never caller arguments or arbitrary metadata."""
        if name in ("ask_notebooks", "search_notebooks"):
            if name == "ask_notebooks":
                for item in value["citations"]:
                    self.sources.setdefault(item["notebook"], []).append(item["source_id"])
            else:
                for item in value["items"]:
                    self.sources.setdefault(item["notebook"], []).append(
                        item["hit"]["chunk"]["source_id"]
                    )
            for status in (value.get("coverage") or value).get("notebooks", []):
                if status.get("code"):
                    self.errors[status["notebook"]] = status["code"]
            return
        if not self.sources:
            return
        ids = next(iter(self.sources.values()))
        if name in ("get_source", "source_status"):
            ids.append(value["id"])
        elif name in ("read_source", "read_passage", "resources/read"):
            ids.append(value["source_id"])
        elif name == "list_sources":
            ids.extend(item["id"] for item in value["items"])
        elif name == "search":
            ids.extend(item["source_id"] for item in value["passages"])
        elif name == "ask":
            ids.extend(item["source_id"] for item in value["citations"])


_current: ContextVar[Read | None] = ContextVar("mcp_read", default=None)


def used(slug: str) -> None:
    # Called only after the relevant scope checks, including in federated search tasks.
    if read := _current.get():
        read.sources.setdefault(slug, [])


@asynccontextmanager
async def connection(registry: DatabaseRegistry, slug: str) -> AsyncIterator[Connection]:
    """Retain the single short metadata/passage checkout through rendering and audit."""
    read = _current.get()
    if read is None:
        async with registry.connection(slug) as conn:
            yield conn
    else:
        read.held = await read.stack.enter_async_context(registry.connection(slug))
        yield read.held


@asynccontextmanager
async def operation(
    tools: "Tools",
    name: str,
    surface: str,
    client: str,
    protocol_version: str | None,
    traceparent: str | None = None,
) -> AsyncIterator[Read]:
    async with AsyncExitStack() as stack:
        read = Read(stack)
        key = _current.set(read)
        error = None
        try:
            yield read
        except BaseException as exc:
            error = failure(exc)["error"] if isinstance(exc, Exception) else "operation_failed"
            raise
        finally:
            _current.reset(key)
            if read.sources:
                with anyio.CancelScope(shield=True):
                    await read.write(
                        tools, name, surface, client, protocol_version, traceparent, error
                    )
