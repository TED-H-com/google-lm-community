"""Allocated segment bytes, not logical payload sizes; categories are disjoint and exhaustive."""

from glm.db.sql import Connection, identifier, one, rows
from glm.dto import StorageStats
from glm.store.vectors import list_sets


async def get(conn: Connection, quota_gb: float = 20) -> StorageStats:
    segments = await rows(conn, "select segment_name,segment_type,bytes from user_segments")
    lobs = await rows(conn, "select table_name,segment_name,index_name from user_lobs")
    indexes = await rows(conn, "select index_name,table_name,index_type from user_indexes")
    models = [
        r["model_name"] for r in await rows(conn, "select model_name from user_mining_models")
    ]
    sets = await list_sets(conn)
    vector_tables = {s.table_name.upper() for s in sets}
    lob_owners = {r[key]: r["table_name"] for r in lobs for key in ("segment_name", "index_name")}
    index_owners = {r["index_name"]: r["table_name"] for r in indexes}

    # Oracle Text creates DR$<index>$... tables; ONNX models create DM$...<model> tables.
    def category(table: str, is_index: bool) -> str:
        if table.startswith("DM$") and any(name in table for name in models):
            return "models"
        if table.startswith(("DR$", "VECTOR$")) or is_index:
            return "indexes"
        if table == "BLOBS":
            return "raw_files"
        if table in {"SOURCE_VERSIONS", "CHUNKS"}:
            return "text"
        if table in vector_tables:
            return "vectors"
        return "other"

    totals = dict.fromkeys(["raw_files", "text", "vectors", "indexes", "models", "other"], 0)
    for row in segments:
        name = row["segment_name"]
        table = lob_owners.get(name, index_owners.get(name, name))
        totals[category(table, "INDEX" in row["segment_type"])] += row["bytes"]
    source_counts = {
        r["status"]: r["n"]
        for r in await rows(
            conn, "select status,count(*) n from sources where deleted_at is null group by status"
        )
    }
    chunks = await one(conn, "select count(*) n from chunks")
    vector_count = 0
    for item in sets:
        if item.lifecycle != "ready":
            continue
        count = await one(conn, f"select count(*) n from {identifier(item.table_name)}")
        vector_count += count["n"] if count else 0
    return StorageStats(
        bytes_by_category=totals,
        total_bytes=sum(totals.values()),
        quota_bytes=int(quota_gb * 1024**3),
        sources_by_status=source_counts,
        chunks=chunks["n"] if chunks else 0,
        vectors=vector_count,
        models=models,
    )
