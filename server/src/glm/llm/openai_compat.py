"""Chat-completions SSE, including endpoints without usage or stream_options support."""

import json
from collections.abc import AsyncGenerator

import httpx

from glm.llm.base import Delta, Final, ImageInput, ModelError, Options, Turn, Usage, http_messages


class OpenAICompatModel:
    def __init__(
        self,
        base_url: str,
        model: str,
        api_key: str | None = None,
        timeout: float = 180,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.base_url, self.model, self.api_key = base_url, model, api_key
        self.timeout, self.transport = timeout, transport

    async def stream(
        self, system: str, turns: list[Turn], options: Options
    ) -> AsyncGenerator[Delta | Final, None]:
        payload = {
            "model": self.model,
            "stream": True,
            "max_tokens": options.max_output_tokens,
            "messages": [{"role": "system", "content": system}, *http_messages(turns)],
        }
        if options.effort:
            payload["reasoning_effort"] = options.effort
        headers = {"Authorization": f"Bearer {self.api_key}"} if self.api_key else {}
        text, stop, usage = "", None, None
        done = False
        try:
            async with httpx.AsyncClient(timeout=self.timeout, transport=self.transport) as client:
                async with client.stream(
                    "POST",
                    self.base_url.rstrip("/") + "/chat/completions",
                    json=payload,
                    headers=headers,
                ) as response:
                    if response.status_code != 200:
                        code = (
                            "model_rate_limited"
                            if response.status_code == 429
                            else "model_api_error"
                        )
                        raise ModelError(
                            code, f"Model service returned HTTP {response.status_code}."
                        )
                    async for line in response.aiter_lines():
                        if not line.startswith("data:"):
                            continue
                        raw = line[5:].strip()
                        if raw == "[DONE]":
                            done = True
                            break
                        data = json.loads(raw)
                        if data.get("error"):
                            raise ModelError(
                                "model_stream_error", "Model service interrupted the stream."
                            )
                        if reported := data.get("usage"):
                            usage = Usage(
                                input_tokens=reported.get("prompt_tokens"),
                                output_tokens=reported.get("completion_tokens"),
                            )
                        for choice in data.get("choices", []):
                            if choice.get("index", 0) != 0:
                                continue
                            part = choice.get("delta", {}).get("content") or ""
                            if part:
                                text += part
                                yield Delta(part)
                            stop = choice.get("finish_reason") or stop
                if stop == "content_filter":
                    raise ModelError("model_refusal", "The model declined this request.")
                if stop is None and not done:
                    raise ModelError(
                        "model_incomplete", "Model stream ended without a finish reason."
                    )
                yield Final(text, stop, usage)
        except (httpx.HTTPError, ValueError, TypeError) as exc:
            raise ModelError(
                "model_connection_error", "Model connection failed or returned invalid data."
            ) from exc

    async def read_images(
        self,
        prompt: str,
        images: list[ImageInput],
        options: Options,
        *,
        system: str = "",
    ) -> str:
        import base64
        from typing import Any

        content: list[dict[str, Any]] = [
            {
                "type": "image_url",
                "image_url": {
                    "url": (
                        f"data:{img.media_type};base64,"
                        f"{base64.standard_b64encode(img.data).decode('ascii')}"
                    ),
                },
            }
            for img in images
        ]
        content.append({"type": "text", "text": prompt})
        messages: list[dict[str, Any]] = []
        if system:
            messages.append({"role": "system", "content": system})
        messages.append({"role": "user", "content": content})
        payload: dict[str, Any] = {
            "model": self.model,
            "stream": True,
            "max_tokens": options.max_output_tokens,
            "messages": messages,
        }
        if options.effort:
            payload["reasoning_effort"] = options.effort
        headers = {"Authorization": f"Bearer {self.api_key}"} if self.api_key else {}
        text, stop = "", None
        done = False
        try:
            async with httpx.AsyncClient(timeout=self.timeout, transport=self.transport) as client:
                async with client.stream(
                    "POST",
                    self.base_url.rstrip("/") + "/chat/completions",
                    json=payload,
                    headers=headers,
                ) as response:
                    if response.status_code != 200:
                        code = (
                            "model_rate_limited"
                            if response.status_code == 429
                            else "model_api_error"
                        )
                        raise ModelError(
                            code, f"Model service returned HTTP {response.status_code}."
                        )
                    async for line in response.aiter_lines():
                        if not line.startswith("data:"):
                            continue
                        raw = line[5:].strip()
                        if raw == "[DONE]":
                            done = True
                            break
                        data = json.loads(raw)
                        if data.get("error"):
                            raise ModelError(
                                "model_stream_error", "Model service interrupted the stream."
                            )
                        for choice in data.get("choices", []):
                            if choice.get("index", 0) != 0:
                                continue
                            part = choice.get("delta", {}).get("content") or ""
                            if part:
                                text += part
                            stop = choice.get("finish_reason") or stop
                if stop == "content_filter":
                    raise ModelError("model_refusal", "The model declined this request.")
                if stop is None and not done:
                    raise ModelError(
                        "model_incomplete", "Model stream ended without a finish reason."
                    )
                if stop != "stop":
                    raise ModelError("model_incomplete", "Page transcription is incomplete.")
                return text
        except (httpx.HTTPError, ValueError, TypeError) as exc:
            raise ModelError(
                "model_connection_error", "Model connection failed or returned invalid data."
            ) from exc
