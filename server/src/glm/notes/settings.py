from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class NotesSettings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="GLM_", extra="ignore")
    public_url: str = ""
    notes_attachment_mb: int = Field(default=20, ge=1, le=200)
