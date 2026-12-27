"""Official async SDK, adaptive thinking and text-only streaming."""

from collections.abc import AsyncGenerator
from typing import Any

import anthropic

from glm.llm.base import Delta, Final, ImageInput, ModelError, Options, Turn, Usage, http_messages


class AnthropicModel:
    def __init__(
        self,
        model: str,
        api_key: str,
        timeout: float = 180,
        *,
        client: Any = None,
    ) -> None:
        self.model, self.api_key, self.timeout = model, api_key, timeout
        self.client = client

    async def stream(
        self, system: str, turns: list[Turn], options: Options
    ) -> AsyncGenerator[Delta | Final, None]:
        # Per-call client owns the connection; no retries after partial output.
        client = self.client or anthropic.AsyncAnthropic(
            api_key=self.api_key, timeout=self.timeout, max_retries=0
        )
        try:
            kwargs: dict[str, Any] = {
                "model": self.model,
                "system": system,
                "messages": http_messages(turns),
                "max_tokens": options.max_output_tokens,
                "thinking": {"type": "adaptive"},
            }
            if options.effort:
                kwargs["output_config"] = {"effort": options.effort}
            async with client.messages.stream(**kwargs) as stream:
                text = ""
                async for part in stream.text_stream:
                    text += part
                    yield Delta(part)
                final = await stream.get_final_message()
                if final.stop_reason == "refusal":
                    raise ModelError("model_refusal", "The model declined this request.")
                uncached = getattr(final.usage, "input_tokens", None)
                cache_creation = getattr(final.usage, "cache_creation_input_tokens", None)
                cache_read = getattr(final.usage, "cache_read_input_tokens", None)
                total_input = (
                    (uncached or 0) + (cache_creation or 0) + (cache_read or 0)
                    if any(v is not None for v in (uncached, cache_creation, cache_read))
                    else None
                )
                yield Final(
                    text,
                    final.stop_reason,
                    Usage(
                        input_tokens=total_input,
                        output_tokens=final.usage.output_tokens,
                        uncached_input_tokens=uncached,
                        cache_creation_input_tokens=cache_creation,
                        cache_read_input_tokens=cache_read,
                    ),
                )
        except anthropic.RateLimitError as exc:
            raise ModelError(
                "model_rate_limited", "Model rate limit reached; try again later."
            ) from exc
        except anthropic.APIStatusError as exc:
            code = "model_overloaded" if exc.status_code == 529 else "model_api_error"
            raise ModelError(
                code, f"Model service returned HTTP {exc.status_code}; try again later."
            ) from exc
        except anthropic.APIConnectionError as exc:
            raise ModelError(
                "model_connection_error", "Could not connect to the model service."
            ) from exc
        finally:
            if self.client is None:
                await client.close()

    async def read_images(
        self,
        prompt: str,
        images: list[ImageInput],
        options: Options,
        *,
        system: str = "",
    ) -> str:
        import base64

        client = self.client or anthropic.AsyncAnthropic(
            api_key=self.api_key, timeout=self.timeout, max_retries=0
        )
        try:
            content: list[dict[str, Any]] = [
                {
                    "type": "image",
                    "source": {
                        "type": "base64",
                        "media_type": img.media_type,
                        "data": base64.standard_b64encode(img.data).decode("ascii"),
                    },
                }
                for img in images
            ]
            content.append({"type": "text", "text": prompt})
            kwargs: dict[str, Any] = {
                "model": self.model,
                "messages": [{"role": "user", "content": content}],
                "max_tokens": options.max_output_tokens,
                "thinking": {"type": "adaptive"},
            }
            if system:
                kwargs["system"] = system
            if options.effort:
                kwargs["output_config"] = {"effort": options.effort}
            async with client.messages.stream(**kwargs) as stream:
                text = ""
                async for part in stream.text_stream:
                    text += part
                final = await stream.get_final_message()
                if final.stop_reason == "refusal":
                    raise ModelError("model_refusal", "The model declined this request.")
                if final.stop_reason != "end_turn":
                    raise ModelError("model_incomplete", "Page transcription is incomplete.")
                return text
        except anthropic.RateLimitError as exc:
            raise ModelError(
                "model_rate_limited", "Model rate limit reached; try again later."
            ) from exc
        except anthropic.APIStatusError as exc:
            code = "model_overloaded" if exc.status_code == 529 else "model_api_error"
            raise ModelError(
                code, f"Model service returned HTTP {exc.status_code}; try again later."
            ) from exc
        except anthropic.APIConnectionError as exc:
            raise ModelError(
                "model_connection_error", "Could not connect to the model service."
            ) from exc
        finally:
            if self.client is None:
                await client.close()
