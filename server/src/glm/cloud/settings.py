"""Cloud settings, independent of the foundation's process configuration."""

from pathlib import Path

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class CloudSettings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="GLM_")

    cloud_config_dir: Path = Path("~/.config/google-lm")
    oci_config_file: Path = Path("~/.oci/config")
    cloud_read_only: bool = False
    cloud_autostart: bool = False
    cloud_autostart_interval: float = Field(default=300, gt=0)
    cloud_http_timeout: float = Field(default=10, gt=0)
    cloud_wait_timeout: float = Field(default=900, gt=0)
    cloud_poll_seconds: float = Field(default=5, gt=0)
    cloud_hint_timeout: float = Field(default=5, gt=0)


# Fallback only when the version API is unavailable; checked 2026-11-10.
FREE_26AI_REGIONS = frozenset(
    {
        "us-phoenix-1",
        "us-sanjose-1",  # Verified by creating an Always Free 26ai database on 2026-11-10.
        "us-ashburn-1",
        "uk-london-1",
        "eu-paris-1",
        "ap-sydney-1",
        "ap-mumbai-1",
        "ap-singapore-1",
        "ap-tokyo-1",
    }
)
REGIONS_CHECKED = "2026-11-10"
