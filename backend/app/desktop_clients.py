"""Find the coding clients on this Mac and learn how each one is signed in.

Only the desktop app uses this. It asks each client's own status command and never
opens a credential itself. A client is ready only if it says that it uses the user's
subscription; an API key, another provider or an answer that is not understood
never counts as that.
"""

import asyncio
import json
import os
import signal
import subprocess
from collections.abc import Iterator, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from app import pairing
from app.client_launch import desktop_environment


ClientStatus = Literal["ready", "missing", "signed_out", "unsupported", "unknown"]

COMMAND_SECONDS = 10
STOP_SECONDS = 2
MAX_OUTPUT_BYTES = 256 * 1024

# The app starts with macOS's own PATH, which has none of the usual install folders.
SYSTEM_FOLDERS = (
    "/opt/homebrew/bin",
    "/usr/local/bin",
    "/Applications/Codex.app/Contents/Resources",
)
_HOME_FOLDERS = (
    ".local/bin",
    ".claude/local",
    ".npm-global/bin",
    ".bun/bin",
    ".volta/bin",
    ".asdf/shims",
    ".local/share/mise/shims",
    "Library/pnpm",
    "Applications/Codex.app/Contents/Resources",
)

_CLAUDE_PLANS = {"pro", "max", "team", "enterprise"}
# Tried in turn and then given to the session, which ignores the user's settings.
# "auto" would move a sign-in from the file to the keychain.
_CODEX_STORES = ("file", "keyring")
# What a session cannot do without. Older versions lack these.
_NEEDED_OPTIONS = {
    "codex": (
        ("exec", "--help"),
        (
            "--ignore-user-config",
            "--ignore-rules",
            "--ephemeral",
            "--json",
            "--web-search",
            "--no-subagents",
            "--disable",
        ),
    ),
    "claude": (
        ("--help",),
        (
            "--restricted",
            "--strict-mcp-config",
            "--tools",
            "--allowedTools",
            "--permission-mode",
        ),
    ),
}


@dataclass(frozen=True, slots=True)
class InstalledClient:
    """A client that is ready, with what a session needs to use the same sign-in."""

    client: str
    binary: str
    environment: Mapping[str, str] = field(repr=False)
    credential_store: str | None = None
    """Where Codex keeps its sign-in."""
    file: tuple[str, int, int] | None = None
    """Which file the binary is, so that an update or a replacement is noticed."""


class ClientNotReady(Exception):
    """The client cannot be used, for the reason in ``status``."""

    def __init__(self, status: ClientStatus) -> None:
        super().__init__(status)
        self.status = status


async def client_status(client: str) -> ClientStatus:
    try:
        await require_ready(client)
    except ClientNotReady as exc:
        return exc.status
    return "ready"


async def require_ready(client: str) -> InstalledClient:
    """Return the installed client, or raise ``ClientNotReady``."""

    binary = find_client(client)
    if binary is None:
        raise ClientNotReady("missing")
    environment = desktop_environment(os.environ, [str(Path(binary).parent), *_folders()])
    try:
        file = _identify(binary)
        await _require_options(client, binary, environment)
        # Last, so that as little time as possible passes before a launch.
        store = None
        if client == "codex":
            store = await _codex_store(binary, environment)
        else:
            await _require_claude_subscription(binary, environment)
    except (OSError, TimeoutError):
        raise ClientNotReady("unknown") from None
    return InstalledClient(client, binary, environment, store, file)


# --- Finding a client ---


def _folders() -> Iterator[str]:
    yield from SYSTEM_FOLDERS
    home = Path.home()
    for folder in _HOME_FOLDERS:
        yield str(home / folder)
    # nvm has no fixed folder for the version in use, so the newest is taken.
    versions = (home / ".nvm/versions/node").glob("v*/bin")
    yield from map(str, sorted(versions, key=_version, reverse=True))


def _version(folder: Path) -> list[int]:
    return [int(part) for part in folder.parent.name[1:].split(".") if part.isdecimal()]


def find_client(client: str) -> str | None:
    """Return the absolute path of the installed client, if there is one."""

    path = [folder for folder in os.environ.get("PATH", "").split(":") if folder.startswith("/")]
    for folder in (*path, *_folders()):
        candidate = os.path.join(folder, client)
        # Unlike Path.is_file, this is also false for what may not be looked at.
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    return None


def _identify(binary: str) -> tuple[str, int, int]:
    # Homebrew and the clients' own updaters point a link at another file.
    status = os.stat(binary)
    return os.path.realpath(binary), status.st_ino, status.st_mtime_ns


# --- Asking it ---


async def _codex_store(binary: str, environment: Mapping[str, str]) -> str:
    """Return the store that holds a ChatGPT sign-in."""

    for store in _CODEX_STORES:
        option = f'cli_auth_credentials_store="{store}"'
        code, output = await run_command(
            [binary, "login", "status", "--config", option], environment, with_stderr=True
        )
        lines = [line.strip() for line in output.splitlines()]
        if code == 0 and "Logged in using ChatGPT" in lines:
            return store
        if any(line.startswith("Logged in") for line in lines):
            raise ClientNotReady("unsupported")
        if "Not logged in" not in lines:
            raise ClientNotReady("unknown")
    raise ClientNotReady("signed_out")


async def _require_claude_subscription(binary: str, environment: Mapping[str, str]) -> None:
    _, output = await run_command([binary, "auth", "status", "--json"], environment)
    try:
        status = json.loads(output)
    except ValueError:
        status = None
    if not isinstance(status, dict) or not isinstance(status.get("loggedIn"), bool):
        raise ClientNotReady("unknown")
    if not status["loggedIn"]:
        raise ClientNotReady("signed_out")
    plan = status.get("subscriptionType")
    if not (
        status.get("authMethod") == "claude.ai"
        and status.get("apiProvider") == "firstParty"
        and not status.get("apiKeySource")
        and isinstance(plan, str)
        and plan.lower() in _CLAUDE_PLANS
    ):
        raise ClientNotReady("unsupported")


async def _require_options(client: str, binary: str, environment: Mapping[str, str]) -> None:
    arguments, options = _NEEDED_OPTIONS[client]
    code, output = await run_command([binary, *arguments], environment)
    if code != 0:
        raise ClientNotReady("unknown")
    if not all(option in output for option in options):
        raise ClientNotReady("unsupported")


async def run_command(
    command: Sequence[str], environment: Mapping[str, str], *, with_stderr: bool = False
) -> tuple[int, str]:
    """Run a short command and return its exit code and output.

    Raises ``TimeoutError`` if it takes too long. The output can name the user's
    account, so callers must neither log nor return it.
    """

    process = await asyncio.create_subprocess_exec(
        *command,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT if with_stderr else subprocess.DEVNULL,
        # Where sessions run, so both see the same settings.
        cwd=pairing.workspace(),
        env=dict(environment),
        start_new_session=True,
    )
    try:
        async with asyncio.timeout(COMMAND_SECONDS):
            output = b""
            while chunk := await process.stdout.read(MAX_OUTPUT_BYTES + 1 - len(output)):
                output += chunk
            if len(output) > MAX_OUTPUT_BYTES:
                raise TimeoutError
            code = await process.wait()
    finally:
        _signal_group(process, signal.SIGKILL)
        # Its exit is only noticed once the output is read to the end.
        with suppress(TimeoutError):
            async with asyncio.timeout(STOP_SECONDS):
                while await process.stdout.read(65536):
                    pass
                await process.wait()
    return code, output.decode("utf-8", "replace")


def _signal_group(process: asyncio.subprocess.Process, number: signal.Signals) -> None:
    # The group can outlive its first process.
    with suppress(ProcessLookupError, PermissionError):
        os.killpg(process.pid, number)


async def stop_process(process: asyncio.subprocess.Process) -> None:
    """End a process started in its own session, and everything it started there."""

    try:
        _signal_group(process, signal.SIGTERM)
        with suppress(TimeoutError):
            await asyncio.wait_for(process.wait(), STOP_SECONDS)
    finally:
        _signal_group(process, signal.SIGKILL)
    await process.wait()
