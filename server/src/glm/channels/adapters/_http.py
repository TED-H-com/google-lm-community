"""Bounded platform HTTP; errors and logs never expose URLs, secrets or platform bodies."""

import asyncio
import hashlib
import logging
import re
import traceback
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qsl, urlsplit

import httpx

from glm.channels.settings import ChannelSettings
from glm.channels.types import DeliveryError
from glm.ingest.http_body import DecodedSizeExceeded, decoded_body

if TYPE_CHECKING:
    from glm.channels.settings import Account

logger = logging.getLogger("httpx")

_SECRETS: set[str] = set()
_BOT_PATH_RE = re.compile(r"(/(?:file/)?bot)(?:[^/\s:]+:[^/\s]+|\[REDACTED\])(/)")
_URL_USERINFO_RE = re.compile(r"(https?://[^/\s:@]+:)[^@\s/]+(@)")
_URL_SECRET_QUERY_RE = re.compile(
    r"([?&](?:token|access_token|secret|key|api_key|sig|signature)=)[^&\s\"']+",
    re.IGNORECASE,
)
_ORIGINAL_FACTORY = logging.getLogRecordFactory()
_ORIGINAL_LOGGER_HANDLE = logging.Logger.handle


def redact(value: str) -> str:
    result = _BOT_PATH_RE.sub(r"\1[REDACTED]\2", value)
    result = _URL_USERINFO_RE.sub(r"\1[REDACTED]\2", result)
    result = _URL_SECRET_QUERY_RE.sub(r"\1[REDACTED]", result)
    for secret in sorted(_SECRETS, key=len, reverse=True):
        if secret and secret in result:
            result = result.replace(secret, "[REDACTED]")
    return result


def _clean_arg(value: Any) -> Any:
    if isinstance(value, str):
        return redact(value)
    if isinstance(value, httpx.URL):
        return redact(str(value))
    if isinstance(value, tuple):
        return tuple(_clean_arg(item) for item in value)
    if isinstance(value, list):
        return [_clean_arg(item) for item in value]
    if isinstance(value, dict):
        return {k: _clean_arg(v) for k, v in value.items()}
    with suppress(Exception):
        as_text = str(value)
        redacted = redact(as_text)
        if redacted != as_text:
            return redacted
    return value


def _redact_record(record: logging.LogRecord) -> logging.LogRecord:
    if isinstance(record.msg, str):
        record.msg = redact(record.msg)
    elif record.msg is not None:
        with suppress(Exception):
            msg_str = str(record.msg)
            if redact(msg_str) != msg_str:
                record.msg = redact(msg_str)
    if record.args:
        record.args = _clean_arg(record.args)
    if record.exc_info and len(record.exc_info) == 3 and record.exc_info[1] is not None:
        exc_val = record.exc_info[1]
        with suppress(Exception):
            if getattr(exc_val, "args", None):
                exc_val.args = tuple(_clean_arg(a) for a in exc_val.args)
            rendered = "".join(traceback.format_exception(*record.exc_info))
            redacted_tb = redact(rendered)
            if redacted_tb != rendered:
                record.exc_text = redacted_tb.rstrip("\n")
    if isinstance(record.exc_text, str):
        record.exc_text = redact(record.exc_text)
    return record


def _record_factory(*args: Any, **kwargs: Any) -> logging.LogRecord:
    return _redact_record(_ORIGINAL_FACTORY(*args, **kwargs))


def _safe_logger_handle(self: logging.Logger, record: logging.LogRecord) -> None:
    _redact_record(record)
    _ORIGINAL_LOGGER_HANDLE(self, record)


logging.setLogRecordFactory(_record_factory)
logging.Logger.handle = _safe_logger_handle  # type: ignore[method-assign]


def register_secret(*values: str) -> None:
    for value in values:
        if value and len(value) >= 4:
            _SECRETS.add(value)


def register_url_secrets(url: str) -> None:
    if not url:
        return
    with suppress(Exception):
        parsed = urlsplit(url)
        # A webhook commonly embeds its credential in an opaque path, with no
        # recognizable token/key field. Treat the whole destination as secret.
        register_secret(url, str(httpx.URL(url)))
        if parsed.path not in {"", "/"}:
            register_secret(parsed.path)
        if parsed.password:
            register_secret(parsed.password)
        for _k, v in parse_qsl(parsed.query):
            register_secret(v)


def public_webhook_url(url: str) -> str:
    if not url:
        return ""
    register_url_secrets(url)
    parsed = urlsplit(url)
    return f"{parsed.scheme}://{parsed.hostname}/[REDACTED]"


def account_key(account: "Account") -> str:
    token = account.token.get_secret_value()
    secret = account.secret.get_secret_value()
    register_secret(token, secret)
    if account.outbound_url:
        register_url_secrets(account.outbound_url)
    digest = hashlib.sha256(f"{token}:{secret}".encode()).hexdigest()[:16]
    safe_outbound = redact(account.outbound_url or "")
    return f"{account.channel}:{account.api_url}:{account.content_url}:{safe_outbound}:{digest}"


class _SafeAsyncClient(httpx.AsyncClient):
    async def send(self, request: httpx.Request, **kwargs: Any) -> httpx.Response:
        safe_url = redact(str(request.url))
        if not safe_url.startswith(("http://", "https://")):
            safe_url = "https://redacted.invalid/"
        safe_headers = {
            k: "[REDACTED]" if k.lower() == "authorization" else redact(v)
            for k, v in request.headers.items()
        }
        safe_request = httpx.Request(request.method, safe_url, headers=safe_headers)
        try:
            response = await super().send(request, **kwargs)
        except httpx.RequestError as exc:
            exc.request = safe_request
            raise
        response.request = safe_request
        return response


_CLIENTS: dict[tuple[int, str], _SafeAsyncClient] = {}


def _get_client(key: str) -> _SafeAsyncClient:
    loop_id = id(asyncio.get_running_loop())
    cache_key = (loop_id, key)
    client = _CLIENTS.get(cache_key)
    if client is None or client.is_closed:
        client = _SafeAsyncClient(
            trust_env=False,
            timeout=ChannelSettings().channel_http_timeout,
        )
        _CLIENTS[cache_key] = client
    return client


async def close_client(key: str) -> None:
    try:
        loop_id = id(asyncio.get_running_loop())
    except RuntimeError:
        return
    client = _CLIENTS.pop((loop_id, key), None)
    if client is not None and not client.is_closed:
        await client.aclose()


async def close_all() -> None:
    try:
        loop_id = id(asyncio.get_running_loop())
    except RuntimeError:
        return
    keys = [k for k in _CLIENTS if k[0] == loop_id]
    clients = [_CLIENTS.pop(k) for k in keys]
    await asyncio.gather(*(c.aclose() for c in clients if not c.is_closed), return_exceptions=True)


@asynccontextmanager
async def deadline() -> AsyncIterator[None]:
    """Bound the whole platform call, including streaming bodies and SDK replies."""
    try:
        async with asyncio.timeout(ChannelSettings().channel_outbound_timeout):
            yield
    except TimeoutError:
        raise DeliveryError("platform_deadline") from None


def failure(response: httpx.Response) -> None:
    if response.status_code < 400:
        return
    delay = response.headers.get("retry-after", "0")
    try:
        payload = response.json()
        delay = payload.get("parameters", {}).get("retry_after", payload.get("retry_after", delay))
    except (ValueError, AttributeError):
        pass
    try:
        retry = max(0, float(delay))
    except (TypeError, ValueError):
        retry = 0
    raise DeliveryError(
        f"platform_http_{response.status_code}",
        permanent=response.status_code in {400, 401, 403, 404, 410},
        retry_after=retry,
    )


async def request(
    method: str,
    url: str,
    *,
    headers: dict[str, str] | None = None,
    data: dict[str, Any] | None = None,
    content: bytes | None = None,
    request_timeout: float | None = None,
    client_key: str | None = None,
) -> dict[str, Any]:
    client = _get_client(client_key or urlsplit(url).netloc)
    timeout = request_timeout or ChannelSettings().channel_http_timeout
    try:
        async with deadline():
            response = await client.request(
                method,
                url,
                headers=headers,
                json=data,
                content=content,
                timeout=timeout,
            )
        if url.endswith("/editMessageText") and response.status_code == 400:
            # A replay after a successful edit is already the desired external state.
            detail = response.json().get("description", "")
            if "message is not modified" in detail.lower():
                return {"ok": True, "result": True}
        failure(response)
        return response.json() if response.content else {}
    except DeliveryError:
        raise
    except (httpx.HTTPError, ValueError):
        pass
    raise DeliveryError("platform_unavailable")


async def download(
    url: str,
    limit: int,
    headers: dict[str, str] | None = None,
    *,
    client_key: str | None = None,
) -> bytes:
    client = _get_client(client_key or urlsplit(url).netloc)
    try:
        async with (
            deadline(),
            client.stream(
                "GET",
                url,
                headers=headers,
                timeout=ChannelSettings().channel_http_timeout,
            ) as response,
        ):
            failure(response)
            if int(response.headers.get("content-length", "0")) > limit:
                raise DeliveryError("file_too_large", permanent=True)
            try:
                parts = [part async for part in decoded_body(response, limit)]
            except DecodedSizeExceeded as exc:
                raise DeliveryError("file_too_large", permanent=True) from exc
            return b"".join(parts)
    except DeliveryError:
        raise
    except (httpx.HTTPError, ValueError):
        pass
    raise DeliveryError("file_download_failed")
