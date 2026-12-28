"""The visible local process that opens a client for each dashboard question.

It registers a single-use code that the user types into the dashboard, then
asks the server once a second which question is active. Every new question
starts one interactive client in this terminal. Nothing is ever retried.
"""

import json
import re
import secrets
import signal
import subprocess
import sys
import termios
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from http.client import HTTPConnection, HTTPException
from types import FrameType
from typing import Any


TICK_SECONDS = 1
REQUEST_SECONDS = 10
STOP_SECONDS = 5
MAX_RESPONSE_BYTES = 64 * 1024

_QUESTION_ID = re.compile(r"[A-Za-z0-9_-]{1,100}")
# Undoes what a client killed by a signal leaves on: the alternate screen, mouse
# and focus reports, bracketed paste, extended keys, a hidden cursor and colors.
_RESET_TERMINAL = (
    "\x1b[?1049l\x1b[?1000l\x1b[?1002l\x1b[?1003l\x1b[?1006l\x1b[?1004l"
    "\x1b[?2004l\x1b[<u\x1b[>4;0m\x1b[?25h\x1b[0m\r\n"
)

StartClient = Callable[[str], subprocess.Popen[bytes]]


class CompanionError(Exception):
    """A connection problem to show the user; never contains a secret."""


class _Server:
    """The companion's three requests. Never uses a proxy or follows redirects."""

    def __init__(self, port: int, pairing_token: str) -> None:
        self._port = port
        self._pairing_token = pairing_token
        self._companion_token: str | None = None

    def start(self, code: str) -> None:
        token = self._post("start", {"code": code}).get("companion_token")
        if not isinstance(token, str) or not token:
            raise CompanionError("The server sent an unexpected response.")
        self._companion_token = token

    def tick(self, exited_id: str | None) -> str | None:
        """Report an exited client and return the ID of the active question."""

        body = {"companion_token": self._companion_token}
        if exited_id is not None:
            body["exited_id"] = exited_id
        reply = self._post("tick", body)
        question_id = reply.get("question_id")
        if "question_id" not in reply or not (
            question_id is None
            or (isinstance(question_id, str) and _QUESTION_ID.fullmatch(question_id))
        ):
            raise CompanionError("The server sent an unexpected response.")
        return question_id

    def stop(self) -> None:
        with suppress(CompanionError):
            self._post("stop", {"companion_token": self._companion_token})

    def _post(self, action: str, body: dict[str, Any]) -> dict[str, Any]:
        connection = HTTPConnection("127.0.0.1", self._port, timeout=REQUEST_SECONDS)
        try:
            connection.request(
                "POST",
                f"/api/handoff/companion/{action}",
                json.dumps(body),
                {
                    "Authorization": f"Bearer {self._pairing_token}",
                    "Content-Type": "application/json",
                },
            )
            response = connection.getresponse()
            status, content = response.status, response.read(MAX_RESPONSE_BYTES)
        except (OSError, HTTPException):
            raise CompanionError(
                f"No connection to Codegraph at http://127.0.0.1:{self._port}. "
                "Check that it is running, then connect again."
            ) from None
        finally:
            connection.close()
        if status == 401:
            raise CompanionError("The server does not accept this pairing. Pair again.")
        if status == 409:
            raise CompanionError("Another terminal is already connected for this client.")
        if not 200 <= status < 300:
            raise CompanionError(f"The server ended the connection (HTTP {status}).")
        try:
            reply = json.loads(content)
        except ValueError:
            reply = None
        if not isinstance(reply, dict):
            raise CompanionError("The server sent an unexpected response.")
        return reply


class _ClientSession:
    """The one client that may be running, and the terminal it borrows."""

    def __init__(self, start_client: StartClient) -> None:
        self._start_client = start_client
        self._terminal = termios.tcgetattr(sys.stdin)
        self._process: subprocess.Popen[bytes] | None = None
        self.question_id: str | None = None

    def start(self, question_id: str) -> bool:
        """Start the client, or return False if it cannot be started."""

        try:
            self._process = self._start_client(question_id)
        except OSError:
            return False
        self.question_id = question_id
        return True

    def wait(self, seconds: float) -> str | None:
        """Wait, and return the question ID if its client exits by itself."""

        if self._process is None:
            time.sleep(seconds)
            return None
        try:
            self._process.wait(seconds)
        except subprocess.TimeoutExpired:
            return None
        question_id = self.question_id
        self._finish()
        return question_id

    def stop(self) -> None:
        if self._process is None:
            return
        self._process.terminate()
        try:
            self._process.wait(STOP_SECONDS)
        except subprocess.TimeoutExpired:
            self._process.kill()
            self._process.wait()
        self._finish()

    def _finish(self) -> None:
        killed = self._process is not None and self._process.returncode < 0
        self._process = self.question_id = None
        # The terminal may be gone if its window was closed.
        with suppress(OSError, termios.error):
            if killed:
                sys.stdout.write(_RESET_TERMINAL)
                sys.stdout.flush()
            # Also discards unread input meant for the client.
            termios.tcsetattr(sys.stdin, termios.TCSAFLUSH, self._terminal)


def connect(client_name: str, port: int, pairing_token: str, start_client: StartClient) -> None:
    """Serve dashboard questions in this terminal until the user stops it."""

    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        raise CompanionError("Run this in an interactive terminal.")

    server = _Server(port, pairing_token)
    session = _ClientSession(start_client)
    code = secrets.token_hex(16)
    server.start(code)
    with _stop_on_signals():
        try:
            print(
                f"Setup code: {code}\n"
                "Enter it in the dashboard within 5 minutes. It works once.\n"
                f"{client_name} will open here for each question you launch. "
                "Keep this terminal open; press Ctrl-C to disconnect.",
                flush=True,
            )
            _serve(client_name, server, session)
        except KeyboardInterrupt:
            pass
        finally:
            for number in _STOP_SIGNALS:
                signal.signal(number, signal.SIG_IGN)
            session.stop()
            server.stop()
    print("Disconnected.")


def _serve(client_name: str, server: _Server, session: _ClientSession) -> None:
    launched: set[str] = set()
    exited_id = None
    while True:
        question_id = server.tick(exited_id)
        exited_id = None
        if session.question_id is not None and session.question_id != question_id:
            session.stop()
            print("The question is closed. Waiting for the next one.", flush=True)
        if question_id is not None and question_id not in launched:
            launched.add(question_id)
            print(f"Question received. Starting {client_name}.", flush=True)
            if not session.start(question_id):
                print(f"{client_name} could not be started.", file=sys.stderr, flush=True)
                exited_id = question_id
                continue
        exited_id = session.wait(TICK_SECONDS)
        if exited_id is not None:
            print(f"{client_name} exited. Waiting for the next question.", flush=True)


_STOP_SIGNALS = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)


@contextmanager
def _stop_on_signals() -> Iterator[None]:
    """Turn a termination or a closed terminal into the same stop as Ctrl-C."""

    def interrupt(_number: int, _frame: FrameType | None) -> None:
        raise KeyboardInterrupt

    previous = {number: signal.signal(number, interrupt) for number in _STOP_SIGNALS}
    try:
        yield
    finally:
        for number, handler in previous.items():
            signal.signal(number, handler)
