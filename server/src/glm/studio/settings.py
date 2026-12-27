from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class StudioSettings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="GLM_")
    studio_context_tokens: int = Field(default=120000, ge=2048, le=2000000)
    studio_total_tokens: int = Field(default=600000, ge=4096)
    studio_output_tokens: int = Field(default=8192, ge=256, le=128000)
    studio_generation_timeout: float = Field(default=600, gt=0, allow_inf_nan=False)
    studio_speech_concurrency: int = Field(default=2, ge=1, le=4)
    studio_speech_retries: int = Field(default=3, ge=1, le=5)
    studio_speech_timeout: float = Field(default=120, gt=0, allow_inf_nan=False)
    studio_scheduled_keep: int = Field(default=14, ge=1, le=365)
    studio_ffmpeg: str = "ffmpeg"
    public_url: str | None = None
