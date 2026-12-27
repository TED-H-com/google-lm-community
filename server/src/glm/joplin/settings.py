from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class JoplinSettings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="GLM_")

    public_url: str | None = None
    joplin_scan_seconds: int = Field(default=30, ge=1)
    joplin_history_days: int = Field(default=30, ge=0)
    joplin_clock_lead_seconds: int = Field(default=300, ge=1)
    joplin_import_mb: int = Field(default=2048, ge=1)
    joplin_import_entries: int = Field(default=100000, ge=1)
