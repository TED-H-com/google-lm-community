"""Stateless Streamable HTTP without a shared router or lifespan registry change."""

import base64
import json
import time
from urllib.parse import urlsplit

from fastapi import APIRouter, Request
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from mcp.server.transport_security import TransportSecuritySettings
from starlette.requests import ClientDisconnect
from starlette.responses import JSONResponse, Response
from starlette.types import Message, Receive, Scope, Send

from glm.api.errors import APIError, DatabaseSessionLimit
from glm.api.routers.answers import service
from glm.api.usage import record_usage
from glm.mcp.auth import NotebookUnavailable, survey
from glm.mcp.server import create_server
from glm.mcp.settings import MCPSettings
from glm.mcp.tools import Tools
from glm.retrieve import federated

prefix = ""
router = APIRouter()


class MCPResponse(Response):
    def __init__(
        self, manager: StreamableHTTPSessionManager, body: bytes, ticket: str | None
    ) -> None:
        super().__init__()
        self.manager, self.body, self.ticket = manager, body, ticket

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        consumed = False

        async def replay() -> Message:
            nonlocal consumed
            if not consumed:
                consumed = True
                return {"type": "http.request", "body": self.body, "more_body": False}
            return await receive()

        async def tagged(message: Message) -> None:
            if message["type"] == "http.response.start" and self.ticket:
                message["headers"].append((b"mcp-session-id", self.ticket.encode()))
            await send(message)

        async with self.manager.run():
            await self.manager.handle_request(scope, replay, tagged)


@router.api_route("/mcp", methods=["GET", "POST", "DELETE"], include_in_schema=False)
@router.api_route("/mcp/{nb}", methods=["GET", "POST", "DELETE"], include_in_schema=False)
async def mcp(request: Request, nb: str | None = None) -> Response:
    try:
        deadline = time.monotonic() + federated.REQUEST_BUDGET_SECONDS
        request.state.request_deadline = deadline
        found = await survey(request, nb, deadline=deadline, any_scopes=("read", "write"))
        settings = MCPSettings()
        body = bytearray()
        async for part in request.stream():
            body.extend(part)
            if len(body) > settings.mcp_max_body_bytes:
                return JSONResponse({"error": "Request body too large"}, 413)
        client_name = "unknown"
        ticket = None
        # The self-reported name is metadata, never an authentication or authorization input.
        # Carry it in the SDK's session header so any process can audit it after initialize.
        received = request.headers.get("mcp-session-id", "")
        if received.startswith("glm.") and len(received) < 2000:
            try:
                client_name = base64.urlsafe_b64decode(received[4:]).decode()[:200]
            except (ValueError, UnicodeError):
                pass
        try:
            data = json.loads(body)
            if isinstance(data, dict) and data.get("method") == "initialize":
                name = data.get("params", {}).get("clientInfo", {}).get("name", "unknown")
                if isinstance(name, str):
                    client_name = name[:200]
                    ticket = "glm." + base64.urlsafe_b64encode(client_name.encode()).decode()
        except (ValueError, AttributeError):
            pass  # SDK owns JSON-RPC validation.
        hosts = ["127.0.0.1:*", "localhost:*", "[::1]:*"]
        origins = ["http://127.0.0.1:*", "http://localhost:*", "http://[::1]:*"]
        if settings.public_url:
            url = urlsplit(settings.public_url)
            hosts.append(url.netloc)
            origins.append(f"{url.scheme}://{url.netloc}")
        tools = Tools(
            service(request),
            found.access,
            unavailable=found.unavailable,
            unchecked=found.note(),
            unchecked_count=found.unchecked,
            verified=found.verified,
            deadline=deadline,
            record_use=lambda slug, tok: record_usage(request, slug, tok),
        )
        server = create_server(
            tools,
            nb,
            client_name,
            protocol_version=request.headers.get("mcp-protocol-version"),
            trace_header=request.headers.get("traceparent"),
        )
        manager = StreamableHTTPSessionManager(
            server,
            stateless=True,
            security_settings=TransportSecuritySettings(
                allowed_hosts=hosts, allowed_origins=origins
            ),
        )
        return MCPResponse(manager, bytes(body), ticket)
    except ClientDisconnect:
        return Response(status_code=499)  # The client left while sending its request.
    except APIError as exc:
        headers = {"WWW-Authenticate": "Bearer"} if exc.problem.status == 401 else {}
        if isinstance(exc, (DatabaseSessionLimit, NotebookUnavailable)):
            headers.update(exc.headers)
        return JSONResponse(
            {"error": exc.problem.code, "detail": exc.problem.detail},
            exc.problem.status,
            headers=headers,
        )
