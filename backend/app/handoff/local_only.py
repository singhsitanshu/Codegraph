"""Keep the handoff routes reachable from this computer only.

The peer check stops other machines. The Host check stops DNS rebinding, where
a website points its own name at 127.0.0.1. The Origin check stops pages other
than the configured local dashboard; programs send no Origin.
"""

import re
from collections.abc import Awaitable, Callable, Collection, MutableMapping
from ipaddress import IPv6Address, ip_address
from typing import Any

from mcp.server.transport_security import RequestBodyLimitMiddleware


Scope = MutableMapping[str, Any]
Receive = Callable[[], Awaitable[MutableMapping[str, Any]]]
Send = Callable[[MutableMapping[str, Any]], Awaitable[None]]
AsgiApp = Callable[[Scope, Receive, Send], Awaitable[None]]

GUARDED_PATHS = ("/mcp", "/api/handoff")
MAX_BODY_BYTES = 512 * 1024

_LOCAL_HOST = r"(localhost|127\.0\.0\.1|\[::1\])(:[0-9]{1,5})?"
LOCAL_HOST = re.compile(_LOCAL_HOST, re.IGNORECASE)
LOCAL_ORIGIN = re.compile(rf"https?://{_LOCAL_HOST}", re.IGNORECASE)


def header_values(scope: Scope, name: bytes) -> list[str]:
    """Return every value sent for one header, so duplicates can be refused."""

    return [value.decode("latin-1") for key, value in scope["headers"] if key == name]


async def send_error(
    send: Send, status: int, detail: str, headers: Collection[tuple[bytes, bytes]] = ()
) -> None:
    """Answer with FastAPI's error shape. ``detail`` must need no JSON escaping."""

    body = f'{{"detail":"{detail}"}}'.encode()
    await send(
        {
            "type": "http.response.start",
            "status": status,
            "headers": [
                (b"content-type", b"application/json"),
                (b"content-length", str(len(body)).encode()),
                (b"cache-control", b"no-store"),
                *headers,
            ],
        }
    )
    await send({"type": "http.response.body", "body": body})


def _is_guarded(scope: Scope) -> bool:
    # The same rule the router uses to take the root path off.
    path, root = scope["path"], scope.get("root_path", "")
    if root and path.startswith(f"{root}/"):
        path = path[len(root) :]
    return any(path == guarded or path.startswith(f"{guarded}/") for guarded in GUARDED_PATHS)


def _is_local_peer(scope: Scope) -> bool:
    try:
        address = ip_address((scope.get("client") or ("",))[0])
    except ValueError:
        return False
    if isinstance(address, IPv6Address) and address.ipv4_mapped:
        address = address.ipv4_mapped
    return address.is_loopback


def _is_allowed_origin(origin: str, allowed: Collection[str]) -> bool:
    return bool(LOCAL_ORIGIN.fullmatch(origin)) and ("*" in allowed or origin in allowed)


class LocalOnlyMiddleware:
    """Refuse handoff requests that do not come from this computer."""

    def __init__(self, app: AsgiApp, allowed_origins: Collection[str]) -> None:
        self.app = app
        self.limited_app = RequestBodyLimitMiddleware(app, MAX_BODY_BYTES)
        self.allowed_origins = allowed_origins

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or not _is_guarded(scope):
            await self.app(scope, receive, send)
            return
        hosts = header_values(scope, b"host")
        origins = header_values(scope, b"origin")
        if (
            not _is_local_peer(scope)
            or len(hosts) != 1
            or not LOCAL_HOST.fullmatch(hosts[0])
            or len(origins) > 1
            or not all(_is_allowed_origin(origin, self.allowed_origins) for origin in origins)
        ):
            await send_error(send, 403, "Only available from this computer")
            return
        await self.limited_app(scope, receive, send)
