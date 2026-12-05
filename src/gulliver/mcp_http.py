"""Access control for `gulliver-mcp --http`.

On loopback (the default) the server is for clients on this machine. Bound to any other address it is reachable
from the network, and every tool runs SQL with the human's credentials, so it must not start open:

  GULLIVER_MCP_TOKEN=...      clients must send `Authorization: Bearer <token>`
  --allowed-host NAME[:PORT]  only requests whose Host header is listed are served (repeatable)

One of the two is required off loopback; both may be combined. The token is read from the environment, never
from a flag, so it does not show up in the process list.
"""

from __future__ import annotations

import hmac
import ipaddress
import json
import os
from typing import Any

TOKEN_ENV = "GULLIVER_MCP_TOKEN"  # noqa: S105 - the name of the variable, not a secret
MIN_TOKEN_CHARS = 16


class HttpAccessError(ValueError):
    """The HTTP options would start an open server; the message says what to set."""


def is_loopback(host: str) -> bool:
    name = (host or "").strip().strip("[]").lower()
    if name == "localhost":
        return True
    try:
        return ipaddress.ip_address(name).is_loopback
    except ValueError:
        return False


def token_from_env() -> str | None:
    token = os.environ.get(TOKEN_ENV, "").strip()
    return token or None


def normalize_hosts(hosts: list[str] | None) -> list[str]:
    out: list[str] = []
    for raw in hosts or []:
        for item in str(raw).split(","):
            host = item.strip().lower()
            if not host:
                continue
            if "/" in host or "*" in host or any(ch.isspace() for ch in host):
                raise HttpAccessError(f"--allowed-host takes a host name with an optional port, such as "
                                      f"gulliver.internal or gulliver.internal:8765, not '{item.strip()}'.")
            if host not in out:
                out.append(host)
    return out


def check_access(host: str, token: str | None, allowed_hosts: list[str]) -> list[str]:
    """Warnings to print before serving. Raises HttpAccessError when the server would be open to the network."""
    if token is not None and len(token) < MIN_TOKEN_CHARS:
        raise HttpAccessError(f"{TOKEN_ENV} must be at least {MIN_TOKEN_CHARS} characters.")
    if is_loopback(host):
        return []
    if token is None and not allowed_hosts:
        raise HttpAccessError(
            f"--host {host} makes the server reachable from the network, and nothing protects it: anyone who can "
            f"connect could run SQL with this server's credentials. Set {TOKEN_ENV} (clients then send "
            "'Authorization: Bearer <token>'), or pass --allowed-host NAME for each host name clients use. "
            "Keep --host 127.0.0.1 for clients on this machine.")
    warnings = [f"warning: serving on {host}, which is reachable from the network. The connection is plain HTTP: "
                "put TLS in front of it (a reverse proxy) before it leaves a trusted network."]
    if token is None:
        warnings.append(f"warning: no {TOKEN_ENV} is set, so any client that sends an allowed Host header "
                        f"({', '.join(allowed_hosts)}) can call the tools. A Host check is not authentication.")
    return warnings


def _host_allowed(header: str, allowed_hosts: list[str]) -> bool:
    host = header.strip().lower()
    if host in allowed_hosts:
        return True
    name = host.rsplit(":", 1)[0] if ":" in host and not host.endswith("]") else host
    return name in allowed_hosts   # an entry without a port allows every port


class AccessMiddleware:
    """ASGI wrapper: refuses HTTP requests without the bearer token (401) or with a Host that is not allowed (421)."""

    def __init__(self, app: Any, token: str | None = None, allowed_hosts: list[str] | None = None):
        self.app = app
        self.token = token.encode() if token else None
        self.allowed_hosts = list(allowed_hosts or [])

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope.get("type") not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return
        headers = {k.lower(): v for k, v in scope.get("headers") or []}
        if self.allowed_hosts and not _host_allowed(headers.get(b"host", b"").decode("latin-1"), self.allowed_hosts):
            await self._refuse(scope, send, 421, "This Host header is not allowed (see --allowed-host).")
            return
        if self.token is not None:
            scheme, _, value = headers.get(b"authorization", b"").partition(b" ")
            if scheme.lower() != b"bearer" or not hmac.compare_digest(value.strip(), self.token):
                await self._refuse(scope, send, 401, "Send 'Authorization: Bearer <token>'.",
                                   [(b"www-authenticate", b"Bearer")])
                return
        await self.app(scope, receive, send)

    @staticmethod
    async def _refuse(scope: dict[str, Any], send: Any, status: int, message: str,
                      extra: list[tuple[bytes, bytes]] | None = None) -> None:
        if scope.get("type") == "websocket":
            await send({"type": "websocket.close", "code": 1008})
            return
        body = json.dumps({"error": message}).encode()
        await send({"type": "http.response.start", "status": status,
                    "headers": [(b"content-type", b"application/json"),
                                (b"content-length", str(len(body)).encode()), *(extra or [])]})
        await send({"type": "http.response.body", "body": body})


def serve(server: Any, host: str, port: int, token: str | None, allowed_hosts: list[str]) -> None:  # pragma: no cover
    """Serve Streamable HTTP behind AccessMiddleware (used when a token or allowed hosts are set)."""
    import inspect

    import uvicorn

    if "host" in inspect.signature(server.streamable_http_app).parameters:  # mcp >= 2
        kwargs: dict[str, Any] = {"host": host}
        if allowed_hosts:
            try:  # the SDK's own Host / Origin check, told about the same hosts
                from mcp.server.transport_security import TransportSecuritySettings

                names = sorted({h for a in allowed_hosts for h in (a, f"{a}:*" if ":" not in a else a)})
                kwargs["transport_security"] = TransportSecuritySettings(
                    enable_dns_rebinding_protection=True, allowed_hosts=names,
                    allowed_origins=[f"{s}://{n}" for n in names for s in ("http", "https")])
            except ImportError:
                pass
        app = server.streamable_http_app(**kwargs)
    else:  # mcp 1.x keeps host/port in settings
        server.settings.host = host
        server.settings.port = port
        app = server.streamable_http_app()
    log_level = str(getattr(getattr(server, "settings", None), "log_level", "info")).lower()
    uvicorn.run(AccessMiddleware(app, token, allowed_hosts), host=host, port=port, log_level=log_level)
