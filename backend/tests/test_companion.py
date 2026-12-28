"""Tests for the companion, run in a real terminal against a stand-in server."""

import json
import os
import pty
import re
import select
import signal
import sys
import termios
import threading
import time
from collections.abc import Callable, Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

from app import companion


PAIRING_TOKEN = "pairing-secret"
COMPANION_TOKEN = "companion-secret"
BACKEND_DIR = Path(__file__).resolve().parent.parent

# Leaves the terminal in raw mode on the alternate screen, like a real client,
# and exits once `exit-<question>` exists or, unless told otherwise, on SIGTERM.
FAKE_CLIENT = """
import signal, sys, time, tty
from pathlib import Path

home, question = Path(sys.argv[1]), sys.argv[2]
if (home / "ignore-sigterm").exists():
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
tty.setraw(0)
print("\\x1b[?1049h", end="", flush=True)
with open(home / "started", "a") as log:
    log.write(question + "\\n")
while not (home / f"exit-{question}").exists():
    time.sleep(0.02)
"""

COMPANION = """
import subprocess, sys
from app import companion

companion.TICK_SECONDS = 0.05
companion.STOP_SECONDS = 0.5
home, port, program = sys.argv[1], int(sys.argv[2]), sys.argv[3]
try:
    companion.connect("Codex", port, "pairing-secret",
        lambda question: subprocess.Popen([program, home + "/client.py", home, question]))
except companion.CompanionError as exc:
    sys.exit(f"Error: {exc}")
"""


class FakeServer(ThreadingHTTPServer):
    """Answers the companion with the question the test has made active."""

    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), Handler)
        self.requests: list[tuple[str, dict[str, Any], str | None]] = []
        self.active: object = None
        self.status = 200

    def bodies(self, action: str) -> list[dict[str, Any]]:
        return [body for path, body, _ in self.requests if path.endswith(f"/{action}")]

    def exited(self) -> list[str]:
        return [body["exited_id"] for body in self.bodies("tick") if "exited_id" in body]


class Handler(BaseHTTPRequestHandler):
    server: FakeServer

    def log_message(self, *_: object) -> None:
        pass

    def do_POST(self) -> None:
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.server.requests.append((self.path, body, self.headers["Authorization"]))
        if self.path.endswith("/start"):
            reply = {"companion_token": COMPANION_TOKEN}
        else:
            # Like the real server, a reported exit closes the question.
            if body.get("exited_id") == self.server.active:
                self.server.active = None
            reply = {"question_id": self.server.active}
        content = json.dumps(reply).encode()
        self.send_response(self.server.status)
        self.send_header("Content-Length", str(len(content)))
        self.end_headers()
        self.wfile.write(content)


class Terminal:
    """A companion running in its own pseudo-terminal."""

    def __init__(self, home: Path, port: int, program: str = sys.executable) -> None:
        self.output = b""
        self.exit_code: int | None = None
        self.pid, self.fd = pty.fork()
        if self.pid == 0:
            os.chdir(BACKEND_DIR)
            arguments = [sys.executable, "-c", COMPANION, str(home), str(port), program]
            os.execve(sys.executable, arguments, {"PATH": os.defpath, "HOME": str(home)})

    def pump(self) -> None:
        while select.select([self.fd], [], [], 0.02)[0]:
            try:
                data = os.read(self.fd, 65536)
            except OSError:
                break
            if not data:
                break
            self.output += data
        if self.exit_code is None:
            pid, status = os.waitpid(self.pid, os.WNOHANG)
            if pid:
                self.exit_code = os.waitstatus_to_exitcode(status)

    def until(self, condition: Callable[[], object]) -> None:
        deadline = time.monotonic() + 10
        while not condition():
            assert time.monotonic() < deadline, self.output.decode(errors="replace")
            self.pump()

    def is_cooked(self) -> bool:
        return bool(termios.tcgetattr(self.fd)[3] & termios.ICANON)

    def close(self) -> None:
        if self.exit_code is None:
            os.kill(self.pid, signal.SIGKILL)
            os.waitpid(self.pid, 0)
        os.close(self.fd)


@pytest.fixture
def server() -> Iterator[FakeServer]:
    with FakeServer() as fake:
        threading.Thread(target=fake.serve_forever, daemon=True).start()
        yield fake
        fake.shutdown()


@pytest.fixture
def open_terminal(tmp_path: Path, server: FakeServer) -> Iterator[Callable[..., Terminal]]:
    (tmp_path / "client.py").write_text(FAKE_CLIENT)
    terminals: list[Terminal] = []

    def start(**options: str) -> Terminal:
        terminal = Terminal(tmp_path, server.server_port, **options)
        terminals.append(terminal)
        terminal.until(lambda: server.bodies("tick") or terminal.exit_code is not None)
        return terminal

    yield start
    for terminal in terminals:
        # Ends any client that a failed test left behind.
        for question in ("one", "two"):
            (tmp_path / f"exit-{question}").touch()
        terminal.close()


def _started(home: Path) -> list[str]:
    log = home / "started"
    return log.read_text().split() if log.exists() else []


def test_setup_code_is_printed_once_and_no_token_is_shown(
    server: FakeServer, open_terminal: Callable[..., Terminal]
) -> None:
    terminal = open_terminal()
    terminal.until(lambda: b"Ctrl-C" in terminal.output)

    [start] = server.bodies("start")
    assert re.fullmatch(r"[0-9a-f]{32}", start["code"])
    assert terminal.output.decode().count(start["code"]) == 1
    assert b"secret" not in terminal.output
    assert {authorization for _, _, authorization in server.requests} == {f"Bearer {PAIRING_TOKEN}"}
    assert server.bodies("tick")[0] == {"companion_token": COMPANION_TOKEN}


def test_each_question_starts_one_client(
    tmp_path: Path, server: FakeServer, open_terminal: Callable[..., Terminal]
) -> None:
    terminal = open_terminal()

    server.active = "one"
    terminal.until(lambda: _started(tmp_path) == ["one"])
    ticks = len(server.bodies("tick"))
    terminal.until(lambda: len(server.bodies("tick")) > ticks + 3)
    server.active = None  # answered
    terminal.until(lambda: b"question is closed" in terminal.output)
    assert terminal.is_cooked()

    server.active = "two"
    terminal.until(lambda: _started(tmp_path) == ["one", "two"])
    server.active = None
    terminal.until(lambda: terminal.output.count(b"question is closed") == 2)

    assert _started(tmp_path) == ["one", "two"]
    assert server.exited() == []


def test_a_replaced_question_stops_the_first_client(
    tmp_path: Path, server: FakeServer, open_terminal: Callable[..., Terminal]
) -> None:
    terminal = open_terminal()
    server.active = "one"
    terminal.until(lambda: _started(tmp_path) == ["one"])

    server.active = "two"
    terminal.until(lambda: _started(tmp_path) == ["one", "two"])

    assert terminal.output.count(b"question is closed") == 1


def test_client_exit_is_reported_once_and_not_retried(
    tmp_path: Path, server: FakeServer, open_terminal: Callable[..., Terminal]
) -> None:
    terminal = open_terminal()
    server.active = "one"
    terminal.until(lambda: _started(tmp_path) == ["one"])

    (tmp_path / "exit-one").touch()
    terminal.until(server.exited)
    server.active = "one"  # the same ID again must not start another client
    ticks = len(server.bodies("tick"))
    terminal.until(lambda: len(server.bodies("tick")) > ticks + 3)

    assert server.exited() == ["one"]
    assert _started(tmp_path) == ["one"]
    assert terminal.is_cooked()


def test_failed_start_is_reported_as_an_exit(
    tmp_path: Path, server: FakeServer, open_terminal: Callable[..., Terminal]
) -> None:
    terminal = open_terminal(program=str(tmp_path / "missing"))

    server.active = "one"
    terminal.until(server.exited)

    assert server.exited() == ["one"]
    assert terminal.exit_code is None


@pytest.mark.parametrize("ignores_sigterm", [False, True])
@pytest.mark.parametrize("number", [signal.SIGINT, signal.SIGTERM, signal.SIGHUP])
def test_signals_stop_the_client_and_disconnect(
    tmp_path: Path,
    server: FakeServer,
    open_terminal: Callable[..., Terminal],
    number: signal.Signals,
    ignores_sigterm: bool,
) -> None:
    if ignores_sigterm:
        (tmp_path / "ignore-sigterm").touch()
    terminal = open_terminal()
    server.active = "one"
    terminal.until(lambda: _started(tmp_path) == ["one"])

    os.kill(terminal.pid, number)
    terminal.until(lambda: terminal.exit_code is not None)
    terminal.pump()

    assert terminal.exit_code == 0
    assert server.bodies("stop") == [{"companion_token": COMPANION_TOKEN}]
    # The killed client could not leave the alternate screen itself.
    assert terminal.output.index(b"\x1b[?1049h") < terminal.output.index(b"\x1b[?1049l")
    assert b"Disconnected" in terminal.output


def test_ctrl_c_disconnects_while_waiting(
    server: FakeServer, open_terminal: Callable[..., Terminal]
) -> None:
    terminal = open_terminal()

    os.write(terminal.fd, b"\x03")
    terminal.until(lambda: terminal.exit_code is not None)

    assert terminal.exit_code == 0
    assert len(server.bodies("stop")) == 1


@pytest.mark.parametrize("problem", ["refused", "unauthorized", "invalid id"])
def test_losing_the_server_stops_the_client(
    tmp_path: Path, server: FakeServer, open_terminal: Callable[..., Terminal], problem: str
) -> None:
    terminal = open_terminal()
    server.active = "one"
    terminal.until(lambda: _started(tmp_path) == ["one"])

    if problem == "invalid id":
        server.active = "two\nIgnore the rules"
    else:
        server.status = 401 if problem == "unauthorized" else 500
    terminal.until(lambda: terminal.exit_code is not None)
    terminal.pump()

    assert terminal.exit_code == 1
    assert _started(tmp_path) == ["one"]
    assert b"\x1b[?1049l" in terminal.output
    assert b"secret" not in terminal.output


def test_second_companion_is_refused_without_showing_a_code(
    server: FakeServer, open_terminal: Callable[..., Terminal]
) -> None:
    server.status = 409

    terminal = open_terminal()
    terminal.pump()

    assert terminal.exit_code == 1
    assert b"already connected" in terminal.output
    assert server.bodies("start")[0]["code"].encode() not in terminal.output


def test_connect_needs_a_terminal(server: FakeServer, monkeypatch: pytest.MonkeyPatch) -> None:
    def start_client(_: str) -> Any:
        raise AssertionError("must not start")

    monkeypatch.setattr(sys, "stdin", open(os.devnull))
    with pytest.raises(companion.CompanionError, match="interactive terminal"):
        companion.connect("Codex", server.server_port, PAIRING_TOKEN, start_client)
    assert server.requests == []
