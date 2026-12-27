from pathlib import Path

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class OpsSettings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="GLM_")

    migration_call_seconds: float = Field(default=600, gt=0)
    blob_call_seconds: float = Field(default=600, gt=0)
    config_dir: Path = Path("~/.config/google-lm")
    build_info_file: Path | None = None
    public_url: str | None = None
    trusted_proxies: str = ""  # Comma-separated IP addresses/CIDRs; empty trusts nobody.
    doctor_check_seconds: float = Field(default=3, gt=0, le=10)
    doctor_total_seconds: float = Field(default=12, gt=0, le=60)
    doctor_model_seconds: float = Field(default=10, gt=0, le=30)
    service_processes: int = Field(default=2, ge=1)
    client_processes: int = Field(default=0, ge=0)
    session_limit: int = Field(default=30, ge=1)
    backup_dir: Path | None = None
    backup_keep: int = Field(default=7, ge=1)
    backup_max_age_hours: float = Field(default=36, gt=0)
    archive_passphrase_file: Path | None = None
    supervisor_restarts: int = Field(default=5, ge=0)
    supervisor_stable_seconds: float = Field(default=60, gt=0)
    supervisor_backoff_seconds: float = Field(default=1, gt=0)

    @field_validator("trusted_proxies")
    @classmethod
    def explicit_proxies(cls, value: str) -> str:
        import ipaddress

        for item in value.split(","):
            if item.strip():
                ipaddress.ip_network(item.strip(), strict=False)
        return value
