"""Budgets for in-database model work, separate from ordinary metadata queries."""

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class OnnxSettings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="GLM_")

    # Model installation is bulk DDL, like migrations (117 MiB on the server).
    onnx_load_call_seconds: float = Field(default=600, ge=0.001)
    # The supported 256 x 512-token batch needs ~53 s at 2500 tokens/s on Always Free.
    # Two times that work plus cold-session overhead fits within two minutes.
    embed_call_seconds: float = Field(default=120, ge=0.001)
