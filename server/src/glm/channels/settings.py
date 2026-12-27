"""Application-level account secrets; never serialize account models to API responses."""

import os
import re
import tomllib
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class ChannelSettings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="GLM_")
    channels_file: Path = Path("~/.config/google-lm/channels.toml")
    public_url: str | None = None
    channel_lookup_timeout: float = Field(default=2, gt=0, le=10)
    channel_database_timeout: float = Field(default=60, gt=0, le=300)
    channel_http_timeout: float = Field(default=30, gt=0, le=120)
    channel_outbound_timeout: float = Field(default=40, gt=0, le=300)
    channel_shutdown_timeout: float = Field(default=5, gt=0, le=60)
    channel_sync_timeout: float = Field(default=55, gt=0, le=300)
    channel_poll_backoff: float = Field(default=1.0, gt=0, le=60)
    channel_route_ttl: float = Field(default=300.0, gt=0, le=86400)
    channel_retention_days: int = Field(default=30, ge=1, le=3650)
    channel_source_ready_max_age: float = Field(default=600.0, gt=0, le=86400)
    channel_command_chat_limit: int = Field(default=10, ge=1, le=1000)
    channel_command_account_limit: int = Field(default=60, ge=1, le=10000)


class Account(BaseModel):
    model_config = ConfigDict(extra="forbid")
    channel: str = Field(pattern=r"^[a-z][a-z0-9_]{0,29}$")
    token: SecretStr = SecretStr("")
    secret: SecretStr = SecretStr("")
    mode: Literal["polling", "webhook", "gateway"] = "polling"
    api_url: str | None = None
    content_url: str | None = None
    outbound_url: str | None = None
    bot_id: str = ""
    bot_name: str = ""
    max_file_bytes: int = Field(default=20 * 1024 * 1024, ge=1, le=200 * 1024 * 1024)

    @model_validator(mode="after")
    def valid(self) -> "Account":
        for value in (self.api_url, self.content_url, self.outbound_url):
            if value:
                url = urlsplit(value)
                if url.scheme not in {"http", "https"} or not url.hostname or url.username:
                    raise ValueError("Account URLs must be HTTP(S) without embedded credentials")
        if self.channel != "webhook" and not self.token.get_secret_value():
            raise ValueError("A bot token is required")
        if self.channel in {"line", "webhook"} or self.mode == "webhook":
            if len(self.secret.get_secret_value()) < 16:
                raise ValueError("A webhook secret of at least 16 characters is required")
        from glm.channels.adapters._http import register_secret

        register_secret(self.token.get_secret_value(), self.secret.get_secret_value())
        return self


def accounts(settings: ChannelSettings | None = None) -> dict[str, Account]:
    path = (settings or ChannelSettings()).channels_file.expanduser()
    if not path.exists():
        return {}
    try:
        data = tomllib.loads(path.read_text())
        result = {}
        for name, raw in data.get("accounts", {}).items():
            if not re.fullmatch(r"[A-Za-z0-9_-]{1,80}", name):
                raise ValueError("Invalid account name")
            for key in ("token", "secret"):
                value = raw.get(key, "")
                if value.startswith("env:"):
                    raw[key] = os.environ[value[4:]]
            result[name] = Account.model_validate(raw)
        return result
    except (ValueError, TypeError, KeyError, AttributeError):
        pass
    # Pydantic errors and HTTP URLs may contain bot tokens: use a fixed public error.
    raise ValueError("Invalid channels configuration; check account fields and secret references")
