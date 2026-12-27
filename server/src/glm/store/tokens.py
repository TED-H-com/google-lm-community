"""High-entropy bearer tokens; plaintext is returned once and never stored."""

import hashlib
import hmac
import secrets
from dataclasses import dataclass
from datetime import timedelta
from typing import Any, Literal

from pydantic import ValidationError

from glm.db.sql import Connection, error_code, execute, one, pagination, rows
from glm.dto import (
    AccessToken,
    CreatedToken,
    CredentialKind,
    Page,
    TokenCreate,
    new_id,
    now,
    utc,
)

ALLOWED_SCOPES = frozenset({"read", "write", "jobs", "tokens", "joplin", "ingest"})
INGEST_PREFIX = "glmi_"
COLUMNS = """id,name,scopes,created_at,last_used_at,expires_at,revoked_at,producer_id,
(select name from publish_producers p where p.id=access_tokens.producer_id) producer"""


class GrantConflictError(ValueError):
    """Destination notebook already holds a conflicting or inactive grant."""


class TokenInactiveError(ValueError):
    """Source token grant is revoked or expired and cannot be copied."""


@dataclass(frozen=True)
class MintedToken:
    id: str
    token: str
    token_hash: str
    kind: CredentialKind


@dataclass(frozen=True)
class StoredMaterial:
    record: AccessToken
    token_hash: str
    kind: CredentialKind


def kind_of(value: AccessToken | dict[str, Any]) -> CredentialKind:
    scopes = value.scopes if isinstance(value, AccessToken) else value.get("scopes", [])
    producer = (
        (value.producer or value.producer_id)
        if isinstance(value, AccessToken)
        else (value.get("producer") or value.get("producer_id"))
    )
    return "publisher" if scopes == ["ingest"] and bool(producer) else "standard"


def mint(kind: CredentialKind = "standard") -> MintedToken:
    prefix = INGEST_PREFIX if kind == "publisher" else ""
    plaintext = prefix + secrets.token_urlsafe(48)
    return MintedToken(
        id=new_id(),
        token=plaintext,
        token_hash=hashlib.sha256(plaintext.encode()).hexdigest(),
        kind=kind,
    )


class GrantValidationError(ValueError):
    """Grant specification failed scope, expiry or credential-kind validation."""


def validate_grant_spec(
    value: TokenCreate, *, kind: CredentialKind | None = None
) -> CredentialKind:
    if (
        not value.scopes
        or len(set(value.scopes)) != len(value.scopes)
        or not set(value.scopes) <= ALLOWED_SCOPES
    ):
        raise GrantValidationError("Unknown, empty or duplicate scopes")
    if value.expires_at and utc(value.expires_at) <= now():
        raise GrantValidationError("expires_at must be in the future")
    try:
        TokenCreate.model_validate(value.model_dump())
    except ValidationError as exc:
        raise GrantValidationError(str(exc)) from exc
    derived: CredentialKind = "publisher" if value.producer else "standard"
    if kind is not None and derived != kind:
        raise GrantValidationError(f"Grant scopes and producer do not match {kind} credential")
    return derived


def _matches_active_grant(
    row: dict[str, Any],
    *,
    token_id: str,
    token_hash: str,
    kind: CredentialKind,
    value: TokenCreate,
) -> bool:
    if row["id"] != token_id or not hmac.compare_digest(row["token_hash"], token_hash):
        return False
    if row["revoked_at"] is not None:
        return False
    row_expires = utc(row["expires_at"]) if row["expires_at"] is not None else None
    req_expires = utc(value.expires_at) if value.expires_at is not None else None
    if row_expires is not None and row_expires <= now():
        return False
    if kind_of(row) != kind:
        return False
    return (
        row["name"] == value.name
        and row["scopes"] == value.scopes
        and row_expires == req_expires
        and row.get("producer") == value.producer
    )


async def insert_grant(
    conn: Connection,
    *,
    token_id: str,
    token_hash: str,
    kind: CredentialKind,
    value: TokenCreate,
    check_existing: bool = False,
) -> tuple[Literal["created", "unchanged"], AccessToken]:
    validate_grant_spec(value, kind=kind)
    if check_existing:
        existing = await one(
            conn,
            f"select {COLUMNS},token_hash from access_tokens where id=:id or token_hash=:hash",
            {"id": token_id, "hash": token_hash},
        )
        if existing is not None:
            if _matches_active_grant(
                existing, token_id=token_id, token_hash=token_hash, kind=kind, value=value
            ):
                return "unchanged", AccessToken.model_validate(existing)
            raise GrantConflictError(
                "Destination notebook already has a conflicting or inactive grant"
            )
    producer_id = None
    if value.producer:
        from glm.store.publish import producer

        producer_id = (await producer(conn, value.producer, create=True))["id"]
    try:
        await execute(
            conn,
            """insert into access_tokens(id,name,token_hash,scopes,expires_at,producer_id)
            values(:id,:name,:hash,:scopes,:expires,:producer)""",
            {
                "id": token_id,
                "name": value.name,
                "hash": token_hash,
                "scopes": value.scopes,
                "expires": value.expires_at,
                "producer": producer_id,
            },
        )
    except Exception as exc:
        if error_code(exc) != 1:
            raise
        existing = await one(
            conn,
            f"select {COLUMNS},token_hash from access_tokens where id=:id or token_hash=:hash",
            {"id": token_id, "hash": token_hash},
        )
        if existing is not None and _matches_active_grant(
            existing, token_id=token_id, token_hash=token_hash, kind=kind, value=value
        ):
            return "unchanged", AccessToken.model_validate(existing)
        raise GrantConflictError(
            "Destination notebook already has a conflicting or inactive grant"
        ) from exc
    row = await one(conn, f"select {COLUMNS} from access_tokens where id=:id", {"id": token_id})
    assert row is not None
    return "created", AccessToken.model_validate(row)


async def create(conn: Connection, value: TokenCreate) -> CreatedToken:
    kind = validate_grant_spec(value)
    minted = mint(kind)
    _, record = await insert_grant(
        conn,
        token_id=minted.id,
        token_hash=minted.token_hash,
        kind=kind,
        value=value,
        check_existing=False,
    )
    return CreatedToken(token=minted.token, record=record)


async def get_by_id(conn: Connection, token_id: str) -> AccessToken | None:
    row = await one(conn, f"select {COLUMNS} from access_tokens where id=:id", {"id": token_id})
    return AccessToken.model_validate(row) if row else None


async def get_material(conn: Connection, token_id: str) -> StoredMaterial | None:
    row = await one(
        conn,
        f"select {COLUMNS},token_hash from access_tokens where id=:id",
        {"id": token_id},
    )
    if row is None:
        return None
    record = AccessToken.model_validate(row)
    return StoredMaterial(record=record, token_hash=row["token_hash"], kind=kind_of(row))


async def read_source_for_copy(conn: Connection, token_id: str) -> StoredMaterial:
    material = await get_material(conn, token_id)
    if material is None:
        raise KeyError(token_id)
    record = material.record
    if record.revoked_at is not None or (
        record.expires_at is not None and utc(record.expires_at) <= now()
    ):
        raise TokenInactiveError("Source token grant is revoked or expired")
    ingest = record.scopes == ["ingest"] and bool(record.producer)
    if ("ingest" in record.scopes) != ingest or bool(record.producer) != ingest:
        raise TokenInactiveError("Source token grant is inconsistent")
    return material


async def verify(
    conn: Connection, plaintext: str, *, record_use: bool = True
) -> AccessToken | None:
    """Verify once; API callers defer usage recording until after the response is sent."""
    digest = hashlib.sha256(plaintext.encode()).hexdigest()
    row = await one(
        conn,
        f"select {COLUMNS},token_hash from access_tokens where token_hash=:hash",
        {"hash": digest},
    )
    valid = hmac.compare_digest(digest, row["token_hash"] if row else "0" * 64)
    if (
        not row
        or not valid
        or row["revoked_at"]
        or (row["expires_at"] and utc(row["expires_at"]) <= now())
    ):
        return None
    ingest = row["scopes"] == ["ingest"] and bool(row.get("producer_id"))
    if (
        ("ingest" in row["scopes"]) != ingest
        or bool(row.get("producer_id")) != ingest
        or plaintext.startswith(INGEST_PREFIX) != ingest
    ):
        return None
    token = AccessToken.model_validate(row)
    if record_use and (
        token.last_used_at is None or token.last_used_at < now() - timedelta(minutes=1)
    ):
        if await touch(conn, token.id):
            token.last_used_at = now()
    return token


async def touch(conn: Connection, token_id: str) -> bool:
    """At most one last-used write per minute across all processes; caller commits."""
    return bool(
        await execute(
            conn,
            """update access_tokens set last_used_at=systimestamp
        where id=:id and revoked_at is null and (last_used_at is null
        or last_used_at < systimestamp - interval '1' minute)""",
            {"id": token_id},
        )
    )


async def list_tokens(
    conn: Connection, *, limit: int = 50, cursor: str | None = None
) -> Page[AccessToken]:
    result = await rows(
        conn,
        f"""select {COLUMNS} from access_tokens
        where (:page_cursor is null or id>:page_cursor)
        order by id fetch first :page_limit rows only""",
        pagination(limit, cursor),
    )
    items = [AccessToken.model_validate(r) for r in result[:limit]]
    return Page(items=items, next_cursor=items[-1].id if len(result) > limit else None)


async def revoke_grant(conn: Connection, token_id: str) -> tuple[AccessToken | None, bool]:
    updated = await execute(
        conn,
        """update access_tokens set revoked_at=systimestamp
        where id=:id and revoked_at is null""",
        {"id": token_id},
    )
    row = await one(conn, f"select {COLUMNS} from access_tokens where id=:id", {"id": token_id})
    if row is None:
        return None, False
    return AccessToken.model_validate(row), bool(updated)


async def revoke_if_present(conn: Connection, token_id: str) -> AccessToken | None:
    record, _ = await revoke_grant(conn, token_id)
    return record


async def revoke(conn: Connection, token_id: str) -> AccessToken:
    record, _ = await revoke_grant(conn, token_id)
    if record is None:
        raise KeyError(token_id)
    return record
