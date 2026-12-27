"""Trust only explicitly configured peers; carry the resolved IP into audit writes."""

import ipaddress
from contextvars import ContextVar

from starlette.types import ASGIApp, Message, Receive, Scope, Send

from glm.ops.settings import OpsSettings

client_address: ContextVar[str | None] = ContextVar("glm_client_address", default=None)

type _Network = ipaddress.IPv4Network | ipaddress.IPv6Network


def _parse_ip(raw: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    try:
        ip = ipaddress.ip_address(raw.strip())
    except ValueError:
        return None
    if isinstance(ip, ipaddress.IPv6Address) and ip.scope_id:
        ip = ipaddress.IPv6Address(int(ip))
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        return ip.ipv4_mapped
    return ip


class TrustedProxies:
    def __init__(self, raw: str) -> None:
        self.always_trust = False
        self.literals: set[str] = set()
        self.networks: list[_Network] = []
        for item in (part.strip() for part in raw.split(",") if part.strip()):
            if item == "*":
                self.always_trust = True
                continue
            try:
                if "/" in item:
                    network = ipaddress.ip_network(item, strict=False)
                    if (
                        isinstance(network, ipaddress.IPv6Network)
                        and network.prefixlen >= 96
                        and network.network_address.ipv4_mapped is not None
                    ):
                        network = ipaddress.IPv4Network(
                            (network.network_address.ipv4_mapped, network.prefixlen - 96)
                        )
                    self.networks.append(network)
                else:
                    addr = _parse_ip(item)
                    if addr is None:
                        raise ValueError()
                    self.networks.append(ipaddress.ip_network(f"{addr}/{addr.max_prefixlen}"))
            except ValueError:
                self.literals.add(item)

    def __contains__(self, host: str | None) -> bool:
        if not host:
            return False
        if self.always_trust or host in self.literals:
            return True
        ip = _parse_ip(host)
        if ip is None:
            return False
        return any(ip in net for net in self.networks if ip.version == net.version)

    def resolve_client_ip(self, x_forwarded_for: str, fallback: str) -> str:
        norm_fallback_ip = _parse_ip(fallback)
        default_ip = str(norm_fallback_ip) if norm_fallback_ip is not None else fallback
        last_trusted = default_ip
        for raw_hop in reversed(x_forwarded_for.split(",")):
            ip = _parse_ip(raw_hop)
            if ip is None:
                # A malformed hop breaks the chain of trust; never bridge across it.
                return last_trusted
            hop = str(ip)
            if hop not in self:
                return hop
            last_trusted = hop
        return last_trusted


def _ensure_sse_headers(headers: list[tuple[bytes, bytes]]) -> list[tuple[bytes, bytes]]:
    content_type = b""
    existing: set[bytes] = set()
    for name, value in headers:
        lower = name.lower()
        existing.add(lower)
        if lower == b"content-type":
            content_type = value.lower()
    if not content_type.startswith(b"text/event-stream"):
        return headers
    updated = list(headers)
    if b"x-accel-buffering" not in existing:
        updated.append((b"x-accel-buffering", b"no"))
    if b"cache-control" not in existing:
        updated.append((b"cache-control", b"no-cache"))
    return updated


class ProxyMiddleware:
    def __init__(self, app: ASGIApp, trusted_proxies: str | None = None) -> None:
        self.app = app
        raw = trusted_proxies if trusted_proxies is not None else OpsSettings().trusted_proxies
        self.trusted = TrustedProxies(raw)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        scope_type = scope.get("type")
        if scope_type not in {"http", "websocket"}:
            await self.app(scope, receive, send)
            return

        active_scope = dict(scope)
        peer = active_scope.get("client")
        peer_host: str | None = peer[0] if peer else None
        peer_port: int = peer[1] if peer and len(peer) > 1 else 0
        if peer_host and (normalized := _parse_ip(peer_host)) is not None:
            peer_host = str(normalized)
            active_scope["client"] = (peer_host, peer_port)

        if peer_host in self.trusted:
            raw_headers: list[tuple[bytes, bytes]] = list(active_scope.get("headers", []))
            xff_values: list[str] = []
            xf_proto: str | None = None
            xf_host: str | None = None
            for name, value in raw_headers:
                lname = name.lower()
                if lname == b"x-forwarded-for":
                    xff_values.append(value.decode("latin1"))
                elif lname == b"x-forwarded-proto":
                    xf_proto = value.decode("latin1").split(",", 1)[0].strip().lower()
                elif lname == b"x-forwarded-host":
                    xf_host = value.decode("latin1").split(",", 1)[0].strip()

            if xff_values and peer_host is not None:
                resolved = self.trusted.resolve_client_ip(", ".join(xff_values), peer_host)
                active_scope["client"] = (resolved, peer_port)
                peer_host = resolved

            if xf_proto in {"http", "https", "ws", "wss"}:
                if scope_type == "websocket":
                    active_scope["scheme"] = xf_proto.replace("http", "ws")
                else:
                    active_scope["scheme"] = xf_proto

            if xf_host:
                encoded_host = xf_host.encode("latin1")
                new_headers = [
                    (k, encoded_host if k.lower() == b"host" else v) for k, v in raw_headers
                ]
                if not any(k.lower() == b"host" for k, _ in new_headers):
                    new_headers.append((b"host", encoded_host))
                active_scope["headers"] = new_headers

        async def wrapped_send(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = list(message.get("headers", []))
                message = {**message, "headers": _ensure_sse_headers(headers)}
            await send(message)

        token = client_address.set(peer_host)
        try:
            await self.app(active_scope, receive, wrapped_send)
        finally:
            client_address.reset(token)
