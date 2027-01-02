"""What the desktop backend is built from: its secret, files, environment and guard."""

import errno
import fcntl
import hashlib
import hmac
import json
import os
import re
import select
import signal
import socket
import subprocess
import threading
import time
from collections.abc import Mapping
from contextlib import suppress
from pathlib import Path

from app.handoff.local_only import AsgiApp, Receive, Scope, Send, header_values, send_error


HOST = "127.0.0.1"
SESSION_HEADER = b"x-codegraph-session"
STATIC_COOKIE = "codegraph_static"
SESSION_INPUT_SECONDS = 10
# CodeGraph.swift and smoke.py wait for exactly this on stdout.
PORT_HELD = b"port-held\n"
CHILD_STOP_SECONDS = 20

_SESSION = re.compile(rb"[0-9a-f]{64}")
# These requests come from paired clients, which send their own bearer token.
_BEARER_PATHS = re.compile(r"/mcp|/api/handoff/companion/[a-z]+")

# Everything else is dropped, so nothing in the user's shell can supply an API
# key or turn on a paid provider or tracing.
_KEPT_VARIABLES = {
    "HOME", "USER", "LOGNAME", "SHELL", "PATH", "TMPDIR", "TZ", "LANG", "SOURCE_TOKEN_LIMIT",
}  # fmt: skip


class StartupError(Exception):
    """A startup problem to show the user; never contains a secret."""


# --- The desktop app's pipes ---


def announce_port() -> None:
    """Tell the app, on the pipe only it reads, that this process holds the port.

    Stdout then becomes stderr. That ends the pipe, so the app has nothing left to
    read, no child inherits it, and later output goes to the log.
    """

    os.write(1, PORT_HELD)
    os.dup2(2, 1)


def read_session() -> tuple[str, int]:
    """Read the session secret from the first line of stdin.

    Also returns a private descriptor for the rest of the pipe. Stdin itself is
    replaced, so that no child process can read from the pipe.
    """

    deadline = time.monotonic() + SESSION_INPUT_SECONDS
    line = b""
    while not line.endswith(b"\n") and len(line) <= 64:
        ready, _, _ = select.select([0], [], [], max(0, deadline - time.monotonic()))
        # Unbuffered, because a buffered reader could still be blocked in its
        # thread when the interpreter exits, which aborts the process.
        byte = os.read(0, 1) if ready else b""
        if not byte:
            break
        line += byte
    if not (line.endswith(b"\n") and _SESSION.fullmatch(line[:-1])):
        raise StartupError("The app did not send a valid session secret on stdin.")

    pipe = os.dup(0)
    null = os.open(os.devnull, os.O_RDONLY)
    os.dup2(null, 0)
    os.close(null)
    return line[:-1].decode("ascii"), pipe


def stop_when_closed(pipe: int) -> None:
    """Send this process SIGTERM once the app closes the pipe, even by crashing."""

    def watch() -> None:
        while os.read(pipe, 4096):
            pass
        os.kill(os.getpid(), signal.SIGTERM)

    threading.Thread(target=watch, name="app-pipe", daemon=True).start()


def stop_remaining_children() -> None:
    """Stop child processes that nothing else will.

    A stop signal can interrupt a sidecar's start at any point, even between
    creating its process and noting that it exists.
    """

    listing = subprocess.run(
        ["/usr/bin/pgrep", "-P", str(os.getpid())],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
    )
    children = {int(pid) for pid in listing.stdout.split()}
    for number, seconds in ((signal.SIGTERM, CHILD_STOP_SECONDS), (signal.SIGKILL, 1)):
        for pid in children:
            with suppress(ProcessLookupError):
                os.kill(pid, number)
        deadline = time.monotonic() + seconds
        while children and time.monotonic() < deadline:
            children = {pid for pid in children if not _has_exited(pid)}
            time.sleep(0.05)


def _has_exited(pid: int) -> bool:
    try:
        return os.waitpid(pid, os.WNOHANG)[0] == pid
    except ChildProcessError:
        return True


# --- Files, port and environment ---


def check_resources(resources: Path) -> None:
    for name in ("web/index.html", "tiktoken"):
        if not (resources / name).exists():
            raise StartupError(f"The app is incomplete: {name} is missing.")


def lock_data(data: Path) -> int:
    """Create the data folder and return a descriptor that locks it while open."""

    data.mkdir(mode=0o700, parents=True, exist_ok=True)
    data.chmod(0o700)
    descriptor = os.open(data / "backend.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(descriptor)
        raise StartupError("CodeGraph is already running with this data folder.") from None
    return descriptor


def reserve_port(port: int) -> socket.socket:
    """Bind the port now, so a conflict is found before the database starts."""

    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind((HOST, port))
    except OSError as exc:
        listener.close()
        if exc.errno == errno.EADDRINUSE:
            raise StartupError(f"Port {port} is already in use.") from None
        raise
    return listener


def base_environment(
    environment: Mapping[str, str], resources: Path, data: Path, port: int
) -> dict[str, str]:
    """Return the environment to run in before the database and model are known."""

    kept = {
        name: value
        for name, value in environment.items()
        if name in _KEPT_VARIABLES or name.startswith("LC_")
    }
    return kept | {
        "CODEGRAPH_DESKTOP": "1",
        # Where the clients that answer questions reach the MCP endpoint.
        "CODEGRAPH_PORT": str(port),
        "SETTINGS_ENV_FILE": "",
        "ENABLE_PAID_API": "false",
        "CORS_ORIGINS": json.dumps([f"http://{HOST}:{port}"]),
        "EMBEDDING_CACHE_PATH": str(data / "cache" / "embeddings.sqlite3"),
        "TIKTOKEN_CACHE_DIR": str(resources / "tiktoken"),
    }


# --- Requests ---


class DesktopGuard:
    """Accept only this app's own window, and paired clients on their own paths.

    The window sends the session secret as a header. A page cannot add a header
    to the scripts and styles it loads, so a request made with the header is
    answered with a cookie that opens the static files and nothing else.
    """

    def __init__(self, app: AsgiApp, session: str, port: int) -> None:
        self.app = app
        self.session = session.encode("ascii")
        self.cookie = hmac.new(self.session, b"static files", hashlib.sha256).hexdigest()
        self.host = f"{HOST}:{port}"

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "lifespan":
            await self.app(scope, receive, send)
            return
        if scope["type"] != "http":
            # The app has no WebSockets; closing before accepting refuses one.
            await send({"type": "websocket.close", "code": 1008})
            return

        origins = header_values(scope, b"origin")
        if header_values(scope, b"host") != [self.host] or origins not in (
            [],
            [f"http://{self.host}"],
        ):
            await send_error(send, 403, "Only available from the CodeGraph app")
            return
        if _BEARER_PATHS.fullmatch(scope["path"]):
            await self.app(scope, receive, send)
            return

        static = _is_static(scope)
        if self._has_session(scope):
            await self.app(scope, receive, self._add_static_headers(send) if static else send)
        elif static and self._has_cookie(scope):
            await self.app(scope, receive, send)
        else:
            await send_error(send, 401, "Open CodeGraph from its app")

    def _has_session(self, scope: Scope) -> bool:
        values = header_values(scope, SESSION_HEADER)
        return len(values) == 1 and hmac.compare_digest(values[0].encode("latin-1"), self.session)

    def _has_cookie(self, scope: Scope) -> bool:
        expected = f"{STATIC_COOKIE}={self.cookie}".encode("ascii")
        return any(
            hmac.compare_digest(cookie.strip().encode("latin-1"), expected)
            for header in header_values(scope, b"cookie")
            for cookie in header.split(";")
        )

    def _add_static_headers(self, send: Send) -> Send:
        cookie = f"{STATIC_COOKIE}={self.cookie}; Path=/; HttpOnly; SameSite=Strict"

        async def send_with_headers(message: Scope) -> None:
            if message["type"] == "http.response.start":
                message["headers"] = [
                    *message.get("headers", ()),
                    (b"set-cookie", cookie.encode("ascii")),
                    # A page kept from before an update would name missing files.
                    (b"cache-control", b"no-cache"),
                ]
            await send(message)

        return send_with_headers


def _is_static(scope: Scope) -> bool:
    path = scope["path"]
    return scope["method"] in ("GET", "HEAD") and (
        path in ("/", "/index.html", "/favicon.ico", "/favicon.svg")
        or path.startswith("/assets/")
    )
