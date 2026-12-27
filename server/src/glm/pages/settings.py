from pathlib import Path

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class PageSettings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="GLM_", extra="ignore")
    page_node: str = "node"
    page_renderer: Path = Path(__file__).with_name("renderer.mjs")
    page_timeout: float = Field(default=5, ge=0.1, le=30)
    page_memory_mb: int = Field(default=96, ge=64, le=256)
    page_concurrency: int = Field(default=2, ge=1, le=4)
