"""Archive settings (``GLM_ARCHIVE_*``), kept out of ``glm.config``."""

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class ArchiveSettings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="GLM_ARCHIVE_")

    # Large objects up to this size travel inline (one round trip per fetch/insert batch);
    # larger ones are streamed through LOB locators in ``chunk_bytes`` pieces.
    inline_lob_bytes: int = Field(default=256 * 1024, ge=1024, le=16 * 1024 * 1024)
    chunk_bytes: int = Field(default=1024 * 1024, ge=16 * 1024, le=32 * 1024 * 1024)
    # One executemany + commit per batch; both limits bound memory during a restore.
    batch_rows: int = Field(default=500, ge=1, le=10_000)
    batch_bytes: int = Field(default=8 * 1024 * 1024, ge=64 * 1024)
    fetch_rows: int = Field(default=500, ge=10, le=10_000)
    # Seconds a restore waits after taking the notebook out of service so that other
    # processes' cached readiness (GLM_READINESS_TTL) expires. Unset: readiness TTL + 1.
    settle_seconds: float | None = Field(default=None, ge=0)
    # A restore mark updated more recently than this means another restore is still running.
    running_seconds: float = Field(default=60, ge=0)
    # Per-database-call deadline for archive work (DDL, flashback reads, large batches).
    call_timeout: float = Field(default=600, gt=0)
    # Argon2id cost for passphrase encryption (RFC 9106 second recommended option).
    kdf_memory_kib: int = Field(default=64 * 1024, ge=8 * 1024, le=1024 * 1024)
    kdf_iterations: int = Field(default=3, ge=1, le=10)
    kdf_lanes: int = Field(default=4, ge=1, le=16)
    # Largest archive the HTTP restore endpoint accepts (bytes); the database quota is 20 GB.
    max_upload_bytes: int = Field(default=20 * 1024**3, ge=1)
    # Size bounds on a single record, a streamed LOB, total records, total uncompressed bytes,
    # and the total bytes held in the spool directory.
    max_record_bytes: int = Field(default=16 * 1024 * 1024, ge=64 * 1024, le=64 * 1024 * 1024)
    max_lob_bytes: int = Field(default=4 * 1024**3, ge=1024 * 1024)
    max_records: int = Field(default=25_000_000, ge=100)
    max_inflated_bytes: int = Field(default=25 * 1024**3, ge=1024 * 1024)
    max_spool_bytes: int = Field(default=22 * 1024**3, ge=1024 * 1024)
    # Passphrase for unattended runs (backup timers). Prefer passphrase_file.
    passphrase: str | None = None
    passphrase_file: str | None = None
