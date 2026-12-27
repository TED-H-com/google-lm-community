from pathlib import Path

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class BrowserSettings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="GLM_")

    web_dist: Path = Path(__file__).resolve().parents[1] / "web_dist"
    session_secret: SecretStr | None = None
    session_seconds: int = Field(default=43200, ge=60, le=604800)
    session_secure: bool = True
