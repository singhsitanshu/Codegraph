"""Pair a local coding client with this server's MCP endpoint.

    python -m app.pairing pair codex|claude [--port 8000]
    python -m app.pairing connect codex|claude [--port 8000]
    python -m app.pairing run codex|claude
    python -m app.pairing revoke codex|claude

Each client gets its own random token in a private file under
``~/.config/codegraph``; the server only reads the token's SHA-256 hash, kept
in a separate file. The client's own configuration refers to the token by
environment variable name. ``connect`` opens the client for each question sent
from the dashboard and ``run`` opens it once; both set that variable. Pairing
again replaces the token.
"""

import argparse
import fcntl
import hashlib
import hmac
import json
import os
import re
import secrets
import shutil
import stat
import subprocess
import sys
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from app import companion
from app.client_launch import (
    CLIENT_NAMES,
    SERVER_NAME,
    TOKEN_VARIABLES,
    claude_header,
    client_arguments,
    client_environment,
    question_prompt,
)


DEFAULT_PORT = 8000
CLIENT_COMMAND_TIMEOUT_SECONDS = 60

# The user's own way to see which sign-in the client uses.
_SIGN_IN_STATUS = {"codex": "codex login status", "claude": "claude auth status"}

_LOCAL_URL = re.compile(r"http://127\.0\.0\.1:\d+/mcp")
_CODEX_SERVER_NAME = re.compile(r"[A-Za-z0-9_-]+")
_SHA256_HEX = re.compile(r"[0-9a-f]{64}")


class PairingError(Exception):
    """A pairing problem to show the user; never contains a token."""


# --- Used by the server ---


def pairing_id(client: str) -> str | None:
    """Return the hash identifying the client's current pairing, if it has one."""

    if client not in TOKEN_VARIABLES:
        return None
    try:
        stored = _hash_path(client).read_text(encoding="ascii").strip()
    except (OSError, UnicodeDecodeError):
        return None
    return stored if _SHA256_HEX.fullmatch(stored) else None


def authenticate(token: str) -> tuple[str, str] | None:
    """Return the client and pairing hash a token belongs to, or ``None``.

    The hashes are read on every call, so pairing again or revoking takes
    effect without restarting the server.
    """

    token_hash = _hash(token)
    for client in TOKEN_VARIABLES:
        current = pairing_id(client)
        if current is not None and hmac.compare_digest(token_hash, current):
            return client, current
    return None


# --- Commands ---


def pair(client: str, port: int = DEFAULT_PORT) -> None:
    """Register the endpoint with the client and give it a new token."""

    binary = _client_binary(client)
    url = f"http://127.0.0.1:{port}/mcp"
    with _locked_directory():
        registered = _registered_url(client, binary)
        if registered is None:
            _register(client, binary, url)
            if _registered_url(client, binary) != url:
                raise PairingError(
                    f"{client} did not keep the expected {SERVER_NAME} settings. "
                    f"Check `{client} mcp get {SERVER_NAME}`; no token was created."
                )
        elif registered != url:
            raise PairingError(
                f"{client} is already set up for {registered}. "
                f"Run `python -m app.pairing revoke {client}` before changing the port."
            )

        # An interruption between these writes leaves a token the server
        # rejects, which pairing again repairs.
        token = secrets.token_urlsafe(32)
        _write_private(_token_path(client), token)
        _write_private(_hash_path(client), _hash(token))


def revoke(client: str) -> None:
    """Stop accepting the client's token and remove its registration."""

    with _locked_directory():
        # The hash goes first: without it the server rejects the token.
        _hash_path(client).unlink(missing_ok=True)
        _token_path(client).unlink(missing_ok=True)
        try:
            binary = _client_binary(client)
            if _registered_url(client, binary) is not None:
                _unregister(client, binary)
        except PairingError as exc:
            raise PairingError(
                f"Access is revoked, but {client}'s settings were left unchanged. {exc}"
            ) from None


def run(client: str) -> None:
    """Replace this process with the interactive client, giving it its token."""

    command, environment, _ = _session(client)
    _print_billing_notice(client)
    os.chdir(_workspace())
    os.execve(command[0], command, environment)


def connect(client: str, port: int = DEFAULT_PORT) -> None:
    """Open the client here for each question sent from the dashboard."""

    command, environment, url = _session(client)
    if url != f"http://127.0.0.1:{port}/mcp":
        raise PairingError(f"{client} is paired with {url}. Pass that port with --port.")
    workspace = _workspace()

    def start_client(question_id: str) -> subprocess.Popen[bytes]:
        return subprocess.Popen(
            [*command, question_prompt(question_id)], cwd=workspace, env=environment
        )

    _print_billing_notice(client)
    companion.connect(CLIENT_NAMES[client], port, _read_token(client), start_client)


def _print_billing_notice(client: str) -> None:
    name = CLIENT_NAMES[client]
    print(
        f"Billing: {name} uses the account it is signed in to. If it has a saved API key, "
        "questions may incur API charges.\n"
        f"To check its sign-in, run `{_SIGN_IN_STATUS[client]}` in another terminal.",
        # `run` replaces this process, which would discard buffered output.
        flush=True,
    )


def _session(client: str) -> tuple[list[str], dict[str, str], str]:
    """Return a paired client's command, its environment and the server's URL."""

    binary = _client_binary(client)
    token = _read_token(client)
    url = _registered_url(client, binary)
    if url is None:
        raise PairingError(
            f"{client} is not registered. Run `python -m app.pairing pair {client}`."
        )
    other_servers = _other_codex_servers(binary) if client == "codex" else []
    command = [binary, *client_arguments(client, url, other_servers)]
    return command, client_environment(os.environ) | {TOKEN_VARIABLES[client]: token}, url


# --- Private files ---


def _directory() -> Path:
    return Path.home() / ".config" / "codegraph"


def _token_path(client: str) -> Path:
    return _directory() / f"{client}.token"


def _hash_path(client: str) -> Path:
    return _directory() / f"{client}.sha256"


def _workspace() -> Path:
    """Return the empty private folder that clients work in.

    It is always the same one, so a client asks whether to trust it only once.
    """

    workspace = _directory() / "workspace"
    workspace.mkdir(mode=0o700, parents=True, exist_ok=True)
    return workspace


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8", "surrogatepass")).hexdigest()


@contextmanager
def _locked_directory() -> Iterator[None]:
    """Create the private directory and hold a lock on it."""

    directory = _directory()
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    descriptor = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        if os.fstat(descriptor).st_uid != os.getuid():
            raise PairingError(f"{directory} belongs to another user.")
        os.fchmod(descriptor, 0o700)
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        yield
    finally:
        os.close(descriptor)


def _write_private(path: Path, content: str) -> None:
    """Atomically replace a file, readable only by the current user."""

    # mkstemp creates the file with mode 0600.
    descriptor, temporary = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(descriptor, "w", encoding="ascii") as file:
            file.write(content)
            file.flush()
            os.fsync(file.fileno())
        os.replace(temporary, path)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise


def _read_token(client: str) -> str:
    """Return the client's token if it is private and still accepted."""

    path = _token_path(client)
    pair_again = f"Run `python -m app.pairing pair {client}`."
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except FileNotFoundError:
        raise PairingError(f"{client} is not paired. {pair_again}") from None
    with os.fdopen(descriptor, encoding="utf-8", errors="replace") as file:
        status = os.fstat(file.fileno())
        if status.st_uid != os.getuid() or stat.S_IMODE(status.st_mode) & 0o077:
            raise PairingError(f"{path} is accessible to other users. {pair_again}")
        token = file.read()
    if _hash(token) != pairing_id(client):
        raise PairingError(f"{client}'s pairing is incomplete. {pair_again}")
    return token


# --- Client settings, changed only through the client's own CLI ---


def _client_binary(client: str) -> str:
    binary = shutil.which(client)
    if binary is None:
        raise PairingError(f"`{client}` was not found on PATH. Install it first.")
    return binary


def _run_client(binary: str, *arguments: str) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(
            [binary, *arguments],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            errors="replace",
            # Where sessions run, so both see the same settings.
            cwd=_workspace(),
            env=client_environment(os.environ),
            timeout=CLIENT_COMMAND_TIMEOUT_SECONDS,
        )
    except subprocess.TimeoutExpired:
        raise PairingError(f"`{Path(binary).name} mcp` did not finish in time.") from None


def _register(client: str, binary: str, url: str) -> None:
    if client == "codex":
        variable = TOKEN_VARIABLES[client]
        arguments = [SERVER_NAME, "--url", url, "--bearer-token-env-var", variable]
    else:
        header = f"Authorization: {claude_header()}"
        arguments = [
            "--transport", "http", "--scope", "user", SERVER_NAME, url, "--header", header,
        ]  # fmt: skip
    _require_success(client, "add", _run_client(binary, "mcp", "add", *arguments))


def _unregister(client: str, binary: str) -> None:
    scope = ["--scope", "user"] if client == "claude" else []
    result = _run_client(binary, "mcp", "remove", *scope, SERVER_NAME)
    _require_success(client, "remove", result)


def _require_success(client: str, action: str, result: subprocess.CompletedProcess[str]) -> None:
    # The client's output is withheld: it may quote other servers' credentials.
    if result.returncode != 0:
        raise PairingError(
            f"`{client} mcp {action}` failed with exit code {result.returncode}. "
            f"Run `{client} mcp list` to check its settings."
        )


def _registered_url(client: str, binary: str) -> str | None:
    """Return the URL of our registration, or ``None`` if the name is free.

    Any other server registered under the same name raises ``PairingError``,
    so it is neither overwritten nor removed.
    """

    json_flag = ["--json"] if client == "codex" else []
    result = _run_client(binary, "mcp", "get", SERVER_NAME, *json_flag)
    if result.returncode != 0:
        if "No MCP server named" in result.stdout + result.stderr:
            return None
        _require_success(client, "get", result)

    parse = _codex_url if client == "codex" else _claude_url
    url = parse(result.stdout)
    if url is None or not _LOCAL_URL.fullmatch(url):
        raise PairingError(
            f"{client} has a different MCP server named {SERVER_NAME}, or its settings "
            f"could not be recognized. Check `{client} mcp get {SERVER_NAME}`, then "
            "rename or remove that server."
        )
    return url


def _codex_url(output: str) -> str | None:
    """Return the URL from ``codex mcp get --json`` if it uses only our token."""

    try:
        transport = json.loads(output)["transport"]
        ours = (
            transport["type"] == "streamable_http"
            and transport["bearer_token_env_var"] == TOKEN_VARIABLES["codex"]
            and not transport.get("http_headers")
            and not transport.get("env_http_headers")
            and not transport.get("http_headers_helper")
        )
        return transport["url"] if ours else None
    except (ValueError, KeyError, TypeError):
        return None


def _claude_url(output: str) -> str | None:
    """Return the URL from ``claude mcp get`` if it uses only our token."""

    settings, _, headers = output.partition("Headers:\n")
    fields = dict(re.findall(r"^  (\w+): (.*)$", settings, re.MULTILINE))
    header_lines = [line.strip() for line in headers.splitlines() if line.startswith("    ")]
    ours = (
        fields.get("Scope", "").startswith("User config")
        and fields.get("Type") == "http"
        and header_lines == [f"Authorization: {claude_header()}"]
    )
    return fields.get("URL") if ours else None


def _other_codex_servers(binary: str) -> list[str]:
    """Return the names of the user's other enabled MCP servers in Codex.

    Plugins are off, as in the session. Their servers are not in the user's
    settings, so disabling one by name would make Codex reject its settings.
    """

    result = _run_client(binary, "mcp", "list", "--json", "--disable", "plugins")
    _require_success("codex", "list", result)
    try:
        names = [server["name"] for server in json.loads(result.stdout) if server["enabled"]]
        if all(_CODEX_SERVER_NAME.fullmatch(name) for name in names):
            return [name for name in names if name != SERVER_NAME]
    except (ValueError, KeyError, TypeError):
        pass
    raise PairingError("Codex's MCP servers could not be read. Check `codex mcp list`.")


# --- Command line ---


def _port(value: str) -> int:
    port = int(value)
    if not 1 <= port <= 65535:
        raise argparse.ArgumentTypeError("must be between 1 and 65535")
    return port


def main(arguments: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m app.pairing",
        description="Pair a local coding client with this server's MCP endpoint.",
    )
    commands = parser.add_subparsers(dest="command", required=True)
    for name, description in (
        ("pair", "register the endpoint and create a new token"),
        ("connect", "open the client here for each question from the dashboard"),
        ("run", "launch the client once with its token"),
        ("revoke", "stop accepting the token and remove the registration"),
    ):
        command = commands.add_parser(name, help=description, description=description)
        command.add_argument("client", choices=TOKEN_VARIABLES)
        if name in ("pair", "connect"):
            command.add_argument("--port", type=_port, default=DEFAULT_PORT)
    options = parser.parse_args(arguments)

    try:
        if options.command == "pair":
            pair(options.client, options.port)
            port_option = "" if options.port == DEFAULT_PORT else f" --port {options.port}"
            print(
                f"Paired {options.client} with http://127.0.0.1:{options.port}/mcp.\n"
                f"Connect it with: python -m app.pairing connect {options.client}{port_option}\n"
                "Sessions started with an earlier token must be restarted."
            )
        elif options.command == "revoke":
            revoke(options.client)
            print(f"Revoked {options.client}'s access and removed its registration.")
        elif options.command == "connect":
            connect(options.client, options.port)
        else:
            run(options.client)
    except (PairingError, companion.CompanionError, OSError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
