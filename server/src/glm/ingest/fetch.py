"""Bounded HTTP fetching with DNS pinning, including each redirect target."""

import asyncio
import ipaddress
import socket
from dataclasses import dataclass
from urllib.parse import urljoin, urlsplit, urlunsplit

import httpx

from glm.ingest.encoding import content_type
from glm.ingest.extract import ExtractionError
from glm.ingest.http_body import DecodedSizeExceeded, decoded_body
from glm.ingest.settings import IngestSettings


@dataclass
class Fetched:
    data: bytes
    media_type: str | None
    final_url: str
    charset: str | None = None


def canonical_url(url: str) -> str:
    try:
        parts = urlsplit(url)
        if parts.scheme.lower() not in {"http", "https"} or not parts.hostname:
            raise ValueError
        if parts.username or parts.password:
            raise ValueError
        port = parts.port
        host = parts.hostname.encode("idna").decode().lower()
        host = f"[{host}]" if ":" in host else host
        if port and port != (443 if parts.scheme == "https" else 80):
            host += f":{port}"
        result = urlunsplit((parts.scheme.lower(), host, parts.path or "/", parts.query, ""))
        if len(result.encode()) > 4000:
            raise ExtractionError("URL exceeds the 4000-byte limit")
        return result
    except (ValueError, UnicodeError) as exc:
        raise ExtractionError(
            "URL must use http or https with a host and no embedded credentials"
        ) from exc


async def resolved(url: str, allow_private: bool) -> tuple[list[str], str]:
    parsed = httpx.URL(canonical_url(url))
    infos = await asyncio.get_running_loop().getaddrinfo(
        parsed.host,
        parsed.port or (443 if parsed.scheme == "https" else 80),
        type=socket.SOCK_STREAM,
    )
    addresses = list(dict.fromkeys(info[4][0] for info in infos))
    if not addresses:
        raise ExtractionError("URL host did not resolve")
    if not allow_private and any(not ipaddress.ip_address(ip).is_global for ip in addresses):
        raise ExtractionError("URL resolves to a non-public address; private URLs are disabled")
    # Connect to the already checked address, retaining Host and TLS SNI for the original host.
    return [str(parsed.copy_with(host=address)) for address in addresses], parsed.host


async def fetch(url: str, settings: IngestSettings | None = None) -> Fetched:
    settings = settings or IngestSettings()
    current = canonical_url(url)
    loop = asyncio.get_running_loop()
    deadline = loop.time() + settings.fetch_timeout
    try:
        async with asyncio.timeout(settings.fetch_timeout):
            async with httpx.AsyncClient(
                trust_env=False,
                headers={
                    "User-Agent": "google-lm/0.1 (research source fetcher)",
                    "Accept-Encoding": "identity",
                },
            ) as client:
                for redirect in range(settings.fetch_redirects + 1):
                    targets, host = await resolved(current, settings.allow_private_urls)
                    for index, target in enumerate(targets):
                        remaining = max(0.001, deadline - loop.time())
                        # Reserve time for later addresses if the first route blackholes.
                        timeout = httpx.Timeout(
                            remaining, connect=remaining / (len(targets) - index)
                        )
                        try:
                            async with client.stream(
                                "GET",
                                target,
                                headers={"Host": urlsplit(current).netloc},
                                extensions={"sni_hostname": host},
                                timeout=timeout,
                            ) as response:
                                if response.status_code in {301, 302, 303, 307, 308}:
                                    if (
                                        redirect == settings.fetch_redirects
                                        or "location" not in response.headers
                                    ):
                                        raise ExtractionError(
                                            "URL redirect limit exceeded or "
                                            "missing redirect location"
                                        )
                                    current = canonical_url(
                                        urljoin(current, response.headers["location"])
                                    )
                                    # Resolve and validate the redirect target next.
                                    break
                                response.raise_for_status()
                                length = response.headers.get("content-length")
                                coding = response.headers.get(
                                    "content-encoding", "identity"
                                ).lower()
                                if (
                                    length
                                    and coding == "identity"
                                    and int(length) > settings.max_bytes
                                ):
                                    raise ExtractionError("URL response exceeds GLM_MAX_UPLOAD_MB")
                                try:
                                    parts = [
                                        part
                                        async for part in decoded_body(response, settings.max_bytes)
                                    ]
                                except DecodedSizeExceeded as exc:
                                    raise ExtractionError(
                                        "URL response exceeds GLM_MAX_UPLOAD_MB"
                                    ) from exc
                                media, charset = content_type(response.headers.get("content-type"))
                                return Fetched(b"".join(parts), media, current, charset)
                        except httpx.TransportError:
                            if index + 1 == len(targets):
                                raise
    except ExtractionError:
        raise
    except httpx.HTTPStatusError as exc:
        raise ExtractionError(
            f"Could not fetch URL (HTTP {exc.response.status_code}); "
            "check the address and access permissions"
        ) from exc
    except (httpx.HTTPError, OSError, TimeoutError, ValueError) as exc:
        # Do not include signed query strings, credentials, or response bodies in job errors.
        raise ExtractionError(
            f"Could not fetch URL ({type(exc).__name__}); check that it is reachable and public"
        ) from exc
    raise ExtractionError("URL redirect limit exceeded")
