"""Hot-reloaded model profiles. API projections contain no keys, paths or base URLs."""

import asyncio
import os
import time
import tomllib
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from glm.llm import cli
from glm.llm.base import ChatModel, ModelError
from glm.llm.settings import ModelSettings


class Profile(BaseModel):
    model_config = ConfigDict(extra="forbid")
    provider: Literal["anthropic", "openai_compat", "cli", "fake"]
    model: str = ""
    label: str | None = None
    api_key_env: str | None = Field(default=None, pattern=r"^[A-Za-z_][A-Za-z0-9_]*$")
    base_url: str | None = None
    runner: Literal["codex", "claude", "agy", "grok"] | None = None
    effort: str | None = None
    vision: bool = False
    behavior: str = "normal"
    delay: float = Field(default=0, ge=0)
    max_input_tokens: int | None = Field(default=None, ge=1024, le=2000000)
    max_output_tokens: int | None = Field(default=None, ge=256, le=128000)


class ModelInfo(BaseModel):
    name: str
    provider: str
    model: str
    label: str
    available: bool
    reason: str | None
    streaming: bool


class ModelList(BaseModel):
    items: list[ModelInfo]
    defaults: dict[str, str | None]


class Profiles:
    def __init__(self, settings: ModelSettings | None = None) -> None:
        self.settings = settings or ModelSettings()
        self.profiles: dict[str, Profile] = {}
        self.defaults: dict[str, str | None] = {}
        self._stamp: tuple[int, int, int, int, int] | None = None
        self._availability: dict[str, tuple[float, bool, str | None]] = {}

    def load(self) -> None:
        path = self.settings.models_file.expanduser()
        try:
            file = path.open("rb")
        except FileNotFoundError:
            file = None
        if file is not None:
            try:
                with file:
                    stat = os.fstat(file.fileno())
                    stamp = (
                        stat.st_dev,
                        stat.st_ino,
                        stat.st_size,
                        stat.st_mtime_ns,
                        stat.st_ctime_ns,
                    )
                    if stamp == self._stamp:
                        return
                    data = tomllib.load(file)
                profiles = {
                    name: Profile.model_validate(value)
                    for name, value in data.get("profiles", {}).items()
                }
                defaults = data.get("defaults", {})
                if not isinstance(defaults, dict) or any(
                    key not in {"chat", "fast", "vision"} or not isinstance(value, str)
                    for key, value in defaults.items()
                ):
                    raise ValueError("Invalid defaults")
            except (ValueError, TypeError, AttributeError) as exc:
                # Validation errors can embed input values, including an accidentally
                # pasted inline key. Never expose those through the HTTP error handler.
                raise ValueError(
                    "Invalid model configuration; check profiles and defaults"
                ) from exc
        else:
            stamp = None
            profiles = {}
            for name, key, url, model in (
                ("openai", "OPENAI_API_KEY", "https://api.openai.com/v1", "gpt-6.1"),
                (
                    "openrouter",
                    "OPENROUTER_API_KEY",
                    "https://openrouter.ai/api/v1",
                    "openai/gpt-6.1",
                ),
                ("xai", "XAI_API_KEY", "https://api.x.ai/v1", "grok-4"),
                (
                    "gemini",
                    "GEMINI_API_KEY",
                    "https://generativelanguage.googleapis.com/v1beta/openai",
                    "gemini-2.5-pro",
                ),
            ):
                if os.getenv(key):
                    profiles[name] = Profile(
                        provider="openai_compat", model=model, api_key_env=key, base_url=url
                    )
            if os.getenv("ANTHROPIC_API_KEY"):
                profiles["opus"] = Profile(
                    provider="anthropic", model="claude-opus-5-5", api_key_env="ANTHROPIC_API_KEY"
                )
            for runner, model in (
                ("codex", "gpt-6-astra"),
                ("claude", "claude-opus-5-5"),
                ("agy", "gemini-4-carbon-low"),
                ("grok", "grok-4"),
            ):
                if cli.binary(runner):
                    profiles[runner] = Profile.model_validate(
                        dict(provider="cli", runner=runner, model=model, effort="low")
                    )
            defaults = {}
        for profile in profiles.values():
            if profile.provider == "anthropic" and not profile.model:
                profile.model = "claude-opus-5-5"
            if profile.provider == "cli" and not profile.runner:
                raise ValueError("CLI profiles require runner")
            if profile.provider == "openai_compat" and not profile.base_url:
                raise ValueError("OpenAI-compatible profiles require base_url")
        self.profiles, self.defaults, self._stamp = profiles, defaults, stamp
        if stamp is not None:
            self._availability.clear()

    async def info(self, name: str, profile: Profile) -> ModelInfo:
        if profile.provider == "cli":
            runner = profile.runner or ""
            if profile.vision:
                v_ok, v_reason = cli.vision_support(runner)
                if not v_ok:
                    return ModelInfo(
                        name=name,
                        provider=profile.provider,
                        model=profile.model,
                        label=profile.label or name,
                        available=False,
                        reason=v_reason,
                        streaming=profile.runner != "codex",
                    )
            cached = self._availability.get(runner)
            if cached is None or time.monotonic() - cached[0] > 30:
                ok, reason = await cli.availability(runner)
                self._availability[runner] = time.monotonic(), ok, reason
            else:
                _, ok, reason = cached
        else:
            key = profile.api_key_env or (
                "ANTHROPIC_API_KEY" if profile.provider == "anthropic" else None
            )
            ok = key is None or bool(os.getenv(key))
            reason = None if ok else f"Environment variable {key} is not set"
        return ModelInfo(
            name=name,
            provider=profile.provider,
            model=profile.model,
            label=profile.label or name,
            available=ok,
            reason=reason,
            streaming=profile.runner != "codex",
        )

    async def listing(self) -> ModelList:
        self.load()
        items = await asyncio.gather(*(self.info(n, p) for n, p in self.profiles.items()))
        available = next(
            (
                i.name
                for preferred in ("codex", "claude", "opus")
                for i in items
                if i.name == preferred and i.available
            ),
            None,
        )
        available = available or next((i.name for i in items if i.available), None)
        return ModelList(
            items=items,
            defaults={
                **{slot: self.defaults.get(slot, available) for slot in ("chat", "fast")},
                **({"vision": self.defaults["vision"]} if "vision" in self.defaults else {}),
            },
        )

    async def resolve(
        self, selected: str | None = None, notebook_settings: dict | None = None, slot: str = "chat"
    ) -> tuple[str, Profile]:
        listing = await self.listing()
        name = (
            selected
            or (notebook_settings or {}).get("models", {}).get(slot)
            or listing.defaults.get(slot)
        )
        if name not in self.profiles:
            raise ModelError("model_unavailable", "No configured model profile is available.")
        info = next(i for i in listing.items if i.name == name)
        if not info.available:
            raise ModelError("model_unavailable", info.reason or "Model is unavailable")
        if slot == "vision":
            profile = self.profiles[name]
            if profile.provider == "cli":
                v_ok, v_reason = cli.vision_support(profile.runner or "")
                if not v_ok:
                    raise ModelError("model_unavailable", v_reason or "CLI does not support vision")
            if not profile.vision:
                raise ModelError(
                    "model_unavailable", f"Model profile {name!r} does not enable vision = true."
                )
        return name, self.profiles[name]

    def build(self, profile: Profile) -> ChatModel:
        if profile.provider == "fake":
            from glm.llm.fake import FakeModel

            return FakeModel(profile.behavior, profile.delay)
        if profile.provider == "cli":
            return cli.CLIModel(profile.runner or "", profile.model, self.settings)
        if profile.provider == "anthropic":
            from glm.llm.anthropic import AnthropicModel

            return AnthropicModel(
                profile.model,
                os.getenv(profile.api_key_env or "ANTHROPIC_API_KEY", ""),
                self.settings.model_timeout,
            )
        from glm.llm.openai_compat import OpenAICompatModel

        return OpenAICompatModel(
            profile.base_url or "",
            profile.model,
            os.getenv(profile.api_key_env) if profile.api_key_env else None,
            self.settings.model_timeout,
        )
