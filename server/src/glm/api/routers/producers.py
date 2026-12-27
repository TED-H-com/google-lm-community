"""Owner controls deliberately outside the publisher credential allowlist."""

from typing import Annotated, Literal

from fastapi import APIRouter, Path, Response
from pydantic import Field, model_validator
from pydantic_core import PydanticCustomError

from glm.api.deps import DB, Owner, TokensActor
from glm.dto import RequestBody
from glm.ingest.publish_models import Revision
from glm.store import publish_control

router = APIRouter(prefix="/notebooks/{nb}/producers", tags=["producers"])
Producer = Annotated[str, Path(pattern=r"^[a-z][a-z0-9_-]{0,63}$")]
Key = Annotated[str, Path(pattern=r"^[A-Za-z0-9][A-Za-z0-9._~-]{0,199}$")]


class Release(RequestBody):
    expected_version: Revision
    mode: Literal["resume", "recreate"]


@router.post("/{producer}/documents/{doc_key}/release", status_code=204)
async def release(
    producer: Producer,
    doc_key: Key,
    body: Release,
    actor: Owner,
    conn: DB,
) -> Response:
    await publish_control.release(
        conn,
        producer,
        doc_key,
        body.expected_version,
        body.mode,
        actor,
    )
    return Response(status_code=204)


@router.delete("/{producer}/tokens", status_code=204)
async def revoke(producer: Producer, actor: TokensActor, conn: DB) -> Response:
    await publish_control.revoke(conn, producer, actor)
    return Response(status_code=204)


class Limits(RequestBody):
    max_stored_mb: float | None = Field(default=None, gt=0, le=1048576, allow_inf_nan=False)
    can_attest: bool | None = Field(default=None, strict=True)

    @model_validator(mode="after")
    def _require_any(self) -> "Limits":
        if self.max_stored_mb is None and self.can_attest is None:
            raise PydanticCustomError("missing", "Field required")
        return self


@router.patch("/{producer}", status_code=204)
async def configure(producer: Producer, body: Limits, actor: Owner, conn: DB) -> Response:
    max_bytes = int(body.max_stored_mb * 1024 * 1024) if body.max_stored_mb is not None else None
    await publish_control.configure(conn, producer, max_bytes, actor, can_attest=body.can_attest)
    return Response(status_code=204)
