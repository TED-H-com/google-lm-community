"""Browser identity revalidation; revocation and expiry take effect on the next request."""

from glm.db.sql import Connection, one
from glm.dto import AccessToken
from glm.store.tokens import COLUMNS


async def session_token(conn: Connection, token_id: str) -> AccessToken | None:
    row = await one(
        conn,
        f"""select {COLUMNS} from access_tokens where id=:id and revoked_at is null
        and (expires_at is null or expires_at>systimestamp)""",
        {"id": token_id},
    )
    return AccessToken.model_validate(row) if row and "ingest" not in row["scopes"] else None
