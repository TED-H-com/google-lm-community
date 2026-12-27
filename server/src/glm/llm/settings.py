from pathlib import Path

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class ModelSettings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="GLM_")

    models_file: Path = Path("~/.config/google-lm/models.toml")
    model_timeout: float = Field(default=180, gt=0)
    cli_temp_dir: Path = Path("~/.cache/google-lm/cli-tmp")
