"""Process settings; notebook credentials belong only in the bootstrap registry."""

import os
from pathlib import Path

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="GLM_")

    databases_file: Path = Path("~/.config/google-lm/databases.toml")
    pool_max: int = Field(default=4, ge=1, le=10)
    client_pool_max: int = Field(default=2, ge=1, le=10)
    pool_retire_grace_seconds: float = Field(default=30, ge=0)
    connect_timeout: float = Field(default=30, gt=0)
    query_timeout: float = Field(default=15, gt=0)
    # Legacy override applies to probe queries only, never the TLS handshake.
    probe_timeout: float | None = Field(default=None, gt=0)
    readiness_ttl: float = Field(default=10, ge=0)
    spool_dir: Path = Field(
        default_factory=lambda: Path(os.getenv("XDG_CACHE_HOME", "~/.cache")) / "google-lm/spool"
    )
    owner_token: SecretStr | None = None
    auth_disabled: bool = False
    onnx_model_path: Path | None = None
    model_cache: Path = Path("~/.cache/google-lm/models")
    worker_concurrency: int = Field(default=8, ge=1)
    notebook_concurrency: int = Field(default=2, ge=1)
    worker_poll_seconds: float = Field(default=1, gt=0)
    worker_idle_seconds: float = Field(default=10, gt=0)
    lease_seconds: int = Field(default=60, ge=3)
    shutdown_grace_seconds: float = Field(default=20, ge=0)
    host: str = "127.0.0.1"
    port: int = Field(default=8000, ge=1, le=65535)

    @field_validator("owner_token", mode="before")
    @classmethod
    def _normalize_owner_token(cls, value: object) -> SecretStr | None:
        if isinstance(value, SecretStr):
            value = value.get_secret_value()
        if isinstance(value, str):
            stripped = value.strip()
            return SecretStr(stripped) if stripped else None
        return None

    def __setattr__(self, name: str, value: object) -> None:
        if name == "owner_token":
            value = self._normalize_owner_token(value)
        super().__setattr__(name, value)
