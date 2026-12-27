"""Conditional extension of ingestion's fetcher using its URL/DNS-pinning SSRF guard.

Kept here because the base fetcher is under parallel review. Every redirect is
validated again; no proxy environment, credentials, or unsigned DNS reconnects.
"""

import asyncio
import hashlib
from contextlib import AsyncExitStack
from dataclasses import dataclass
from urllib.parse import urljoin, urlsplit
from urllib.robotparser import RobotFileParser

import httpx

from glm.asyncio_tools import protected
from glm.ingest.extract import ExtractionError
from glm.ingest.fetch import canonical_url, resolved
from glm.ingest.http_body import DecodedSizeExceeded, decoded_body
from glm.ingest.settings import IngestSettings
from glm.learn.runtime import Runtime
from glm.learn.settings import LearnSettings
from glm.store import learn

AGENT = "google-lm/0.1 (research source fetcher)"


@dataclass
class Document:
    data: bytes
    media_type: str | None
    final_url: str
    status: int = 200
    etag: str | None = None
    last_modified: str | None = None


class Fetcher:
    def __init__(self, runtime: Runtime) -> None:
        self.runtime = runtime
        self.settings = IngestSettings()
        self.max_bytes = min(LearnSettings().learn_fetch_bytes, self.settings.max_bytes)
        self.robots: dict[str, RobotFileParser | None] = {}

    async def allowed(self, url: str) -> None:
        parts = urlsplit(url)
        root = f"{parts.scheme}://{parts.netloc}"
        if root not in self.robots:
            # Only validators are persisted, never bodies. A 304 here has no rules
            # to parse and must not turn yesterday's denial into permission.
            document = await self.get(
                root + "/robots.txt", robots=False, allow_missing=True, conditional=False
            )
            if document.status in {404, 410}:
                self.robots[root] = None
            elif document.status in {401, 403}:
                raise ExtractionError("robots.txt denies automated access")
            else:
                parser = RobotFileParser()
                parser.parse(document.data.decode("utf-8", errors="replace").splitlines())
                self.robots[root] = parser
        rules = self.robots[root]
        if rules:
            if not rules.can_fetch("google-lm", url):
                raise ExtractionError("robots.txt disallows this URL")
            # Do not silently violate crawl-delay/request-rate. Such hosts are deferred
            # until a host-wide throttler is available across workers.
            if rules.crawl_delay("google-lm") or rules.request_rate("google-lm"):
                raise ExtractionError("robots.txt requests rate limiting; automatic fetch deferred")

    async def _refund_failed(self, day: str, amount: int) -> None:
        async with self.runtime.write() as conn:
            await learn.refund_bytes(conn, day, amount)

    async def get(
        self,
        url: str,
        *,
        robots: bool = True,
        allow_missing: bool = False,
        trusted_service: bool = False,
        source_fetch: bool = False,
        conditional: bool = True,
        headers_only: bool = False,
    ) -> Document:
        url = canonical_url(url)
        async with self.runtime.ctx.connection() as conn:
            cached = await learn.http_info(conn, url) if conditional else None
        limit_bytes = self.settings.max_bytes if source_fetch else self.max_bytes
        current = url
        reservation: tuple[str, int] | None = None
        used = 0
        try:
            async with asyncio.timeout(self.settings.fetch_timeout):
                async with httpx.AsyncClient(
                    timeout=self.settings.fetch_timeout, trust_env=False
                ) as client:
                    for redirect in range(self.settings.fetch_redirects + 1):
                        if robots:
                            await self.allowed(current)
                        targets, host = await resolved(
                            current, self.settings.allow_private_urls or trusted_service
                        )
                        headers = {
                            "User-Agent": AGENT,
                            "Accept-Encoding": "identity",
                            "Host": urlsplit(current).netloc,
                        }
                        if cached and conditional and current == url:
                            if cached.get("etag"):
                                headers["If-None-Match"] = cached["etag"]
                            if cached.get("last_modified"):
                                headers["If-Modified-Since"] = cached["last_modified"]
                        async with self.runtime.ctx.connection() as conn:
                            usage = await learn.usage(conn)
                        allowance = min(
                            limit_bytes,
                            self.runtime.policy.limits()["bytes"] - usage.get("bytes", 0),
                        )
                        if headers_only:
                            allowance = 0
                        if allowance <= 0 and not headers_only:
                            raise learn.BudgetExceeded("bytes")
                        day = await self.runtime.reserve(pages_fetched=1, bytes=allowance)
                        reservation = (day, allowance)
                        used = 0
                        async with AsyncExitStack() as stack:
                            response: httpx.Response | None = None
                            # All connection attempts together may use half of the time allowed.
                            connect = self.settings.fetch_timeout / (2 * len(targets))
                            for index, target in enumerate(targets):
                                try:
                                    response = await stack.enter_async_context(
                                        client.stream(
                                            "GET",
                                            target,
                                            headers=headers,
                                            extensions={"sni_hostname": host},
                                            timeout=httpx.Timeout(
                                                self.settings.fetch_timeout, connect=connect
                                            ),
                                        )
                                    )
                                    break
                                except httpx.TransportError:
                                    # Another checked address of the same host may still answer
                                    # (a route that swallows packets, for example).
                                    if index + 1 == len(targets):
                                        raise
                            assert response is not None
                            status = response.status_code
                            if status in {301, 302, 303, 307, 308}:
                                if (
                                    redirect == self.settings.fetch_redirects
                                    or "location" not in response.headers
                                ):
                                    raise ExtractionError("URL redirect limit exceeded")
                                current = canonical_url(
                                    urljoin(current, response.headers["location"])
                                )
                                # Trusted private search access never extends to redirects.
                                trusted_service = False
                                async with self.runtime.write() as conn:
                                    await learn.refund_bytes(conn, day, allowance)
                                reservation = None
                                continue
                            if status == 304 or headers_only:
                                if status != 304:
                                    response.raise_for_status()
                                data = b""
                                used = 0
                            else:
                                if not (allow_missing and status in {401, 403, 404, 410}):
                                    response.raise_for_status()
                                chunks: list[bytes] = []
                                used = 0
                                try:
                                    async for chunk in decoded_body(response, allowance):
                                        used += len(chunk)
                                        chunks.append(chunk)
                                except DecodedSizeExceeded as exc:
                                    used = allowance
                                    raise (
                                        learn.BudgetExceeded("bytes")
                                        if allowance < limit_bytes
                                        else ExtractionError(
                                            "URL response exceeds GLM_MAX_UPLOAD_MB"
                                            if source_fetch
                                            else "Learning fetch exceeds per-page byte limit"
                                        )
                                    ) from exc
                                data = b"".join(chunks)
                            raw_sha = (
                                (cached or {}).get("raw_sha256")
                                if status == 304
                                else None
                                if headers_only
                                else hashlib.sha256(data).hexdigest()
                            )
                            result = {
                                "status": status,
                                "media_type": (cached or {}).get("media_type")
                                if status == 304
                                else response.headers.get("content-type", "").split(";")[0] or None,
                                "etag": (
                                    str(
                                        response.headers.get("etag")
                                        or ((cached or {}).get("etag") if status == 304 else "")
                                    )
                                )[:1000]
                                if response.headers.get("etag")
                                or (status == 304 and (cached or {}).get("etag"))
                                else None,
                                "last_modified": (
                                    str(
                                        response.headers.get("last-modified")
                                        or (
                                            (cached or {}).get("last_modified")
                                            if status == 304
                                            else ""
                                        )
                                    )
                                )[:1000]
                                if response.headers.get("last-modified")
                                or (status == 304 and (cached or {}).get("last_modified"))
                                else None,
                                "raw_sha256": raw_sha,
                                "final_url": current,
                            }
                            async with self.runtime.write() as conn:
                                await learn.refund_bytes(conn, day, allowance - used)
                                if status in {200, 304}:
                                    await learn.save_http(conn, url, result)
                            reservation = None
                            return Document(
                                data,
                                result["media_type"],
                                current,
                                status,
                                result["etag"],
                                result["last_modified"],
                            )
        except ExtractionError:
            raise
        except (httpx.HTTPError, OSError, TimeoutError, ValueError) as exc:
            raise ExtractionError(
                f"Learning fetch failed ({type(exc).__name__}); retry after backoff"
            ) from exc
        finally:
            if reservation:
                day, reserved = reservation
                # No response body was consumed on HTTP/connect errors. Account for
                # partial downloads, but return known unused allowance even on cancellation.
                await protected(self._refund_failed(day, max(0, reserved - used)))
        raise ExtractionError("URL redirect limit exceeded")
