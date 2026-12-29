from pathlib import Path

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class MCPSettings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="GLM_")

    public_url: str | None = None
    read_audit_days: int = Field(default=30, ge=1, le=365)
    # Explicit local import root; absent means file_path is disabled even on stdio.
    mcp_file_root: Path | None = None
    mcp_page_size: int = Field(default=50, ge=1, le=200)
    mcp_max_body_bytes: int = Field(default=2_000_000, ge=1024, le=20_000_000)
    # Within one answer stage, at most one MCP progress notification per this many seconds.
    mcp_progress_interval: float = Field(default=5, gt=0)
    # Global endpoints check every notebook in parallel, each within this limit.
    mcp_probe_seconds: float = Field(default=3, gt=0)
    # A notebook that did not answer in time is reported unreachable for this long
    # without being probed again.
    mcp_unreachable_seconds: float = Field(default=15, ge=0)
