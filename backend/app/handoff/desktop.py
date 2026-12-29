"""Answer a dashboard question in the desktop app, without pairing a client first.

The user asks for each question, and its client starts once the page has polled.
Codex runs in the background without a shell. Claude Code runs as itself in a
terminal that the page shows, where the user answers whatever it asks. Either one
gets a token that reaches only its own question and ends with it, and is stopped as
soon as the question is answered, cancelled or expired, or the app quits.
"""

import asyncio
import logging
import os
import secrets
import subprocess
import time
from contextlib import suppress

from app import pairing
from app.client_launch import (
    CLIENT_NAMES,
    TOKEN_VARIABLES,
    claude_terminal_arguments,
    codex_exec_arguments,
    question_prompt,
)
from app.desktop_clients import (
    ClientNotReady,
    ClientStatus,
    InstalledClient,
    client_status,
    require_ready,
    stop_process,
)
from app.handoff.companions import LaunchRefused
from app.handoff.questions import Client, HandoffError, HandoffQuestions, Question, questions
from app.handoff.terminal import Terminal


logger = logging.getLogger(__name__)

STATUS_SECONDS = 10
"""How long a sign-in status is reported without asking the client again."""

_CLIENTS: tuple[Client, ...] = ("codex", "claude")
_SIGN_IN = {
    "codex": "Run `codex login` in Terminal and sign in with ChatGPT",
    "claude": "Run `claude auth login` in Terminal and sign in with your Claude subscription",
}


def _refusal(client: Client, status: ClientStatus) -> str:
    name = CLIENT_NAMES[client]
    return {
        "missing": f"{name} was not found on this Mac. Install it, then try again",
        "signed_out": f"{name} is not signed in. {_SIGN_IN[client]}",
        "unsupported": (
            f"{name} is too old, or is signed in with an API key or another account that "
            f"cannot be used here. Update it. {_SIGN_IN[client]}"
        ),
    }.get(status, f"{name} could not be checked. Try again")


class DesktopLauncher:
    """Starts and stops the clients, at most one question at a time for each."""

    def __init__(self, questions: HandoffQuestions) -> None:
        self._questions = questions
        self._current: dict[Client, Question] = {}
        self._terminals: dict[str, Terminal] = {}
        self._tasks: set[asyncio.Task[None]] = set()
        self._statuses: dict[Client, tuple[float, ClientStatus]] = {}

    async def statuses(self) -> dict[Client, ClientStatus]:
        """Report whether each client can answer a question now."""

        found = await asyncio.gather(*(self._status(client) for client in _CLIENTS))
        return dict(zip(_CLIENTS, found, strict=True))

    async def _status(self, client: Client) -> ClientStatus:
        checked_at, status = self._statuses.get(client, (0.0, "unknown"))
        if not checked_at or time.monotonic() - checked_at > STATUS_SECONDS:
            status = await client_status(client)
            self._statuses[client] = (time.monotonic(), status)
        return status

    async def create(self, client: Client, repo_name: str, message: str) -> tuple[Question, str]:
        """Create a question whose first poll starts the client."""

        self._require_free(client)
        try:
            # Never from the last report: the sign-in may have changed since.
            installed = await require_ready(client)
        except ClientNotReady as exc:
            self._statuses[client] = (time.monotonic(), exc.status)
            raise LaunchRefused(_refusal(client, exc.status)) from None
        self._statuses[client] = (time.monotonic(), "ready")
        # Another request may have come first in the meantime.
        self._require_free(client)

        token = secrets.token_urlsafe(32)

        def launch(question: Question) -> None:
            task = asyncio.create_task(self._run(question, installed, token))
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)

        question, poll_token = self._questions.create(
            client, repo_name, message, launch=launch, token=token
        )
        self._current[client] = question
        return question, poll_token

    def exchange(self, question: Question, typed: bytes, columns: int, rows: int) -> bytes:
        """Type into a question's terminal and return what it printed since."""

        if question.launch is None or question.agent.client != "claude":
            raise HandoffError("This question has no terminal")
        terminal = self._terminals.get(question.id)
        # It opens shortly after the first poll.
        return b"" if terminal is None else terminal.exchange(typed, columns, rows)

    async def finish(self) -> None:
        """Wait until every client is stopped, once all questions have ended."""

        if self._tasks:
            await asyncio.wait(self._tasks)
        self._current.clear()
        self._statuses.clear()

    def _require_free(self, client: Client) -> None:
        self._questions.remove_expired()
        current = self._current.get(client)
        if current is not None and current.is_open:
            raise LaunchRefused(f"{CLIENT_NAMES[client]} is still working on another question")

    async def _run(self, question: Question, installed: InstalledClient, token: str) -> None:
        name = CLIENT_NAMES[installed.client]
        answer = self._run_codex if installed.client == "codex" else self._run_claude
        environment = {**installed.environment, TOKEN_VARIABLES[installed.client]: token}
        if not question.is_open:
            return
        try:
            url = f"http://127.0.0.1:{os.environ['CODEGRAPH_PORT']}/mcp"
            await answer(question, installed, url, environment)
            # Changes nothing if the question is over, which is why it was stopped.
            question.fail(f"{name} closed before it submitted an answer")
        except Exception as exc:
            # The error itself may quote the command.
            logger.error("%s could not run: %s", name, type(exc).__name__)
            question.fail(f"{name} could not be started")

    async def _run_codex(
        self, question: Question, installed: InstalledClient, url: str, environment: dict[str, str]
    ) -> None:
        process = await asyncio.create_subprocess_exec(
            installed.binary,
            *codex_exec_arguments(url, installed.credential_store or "file"),
            stdin=subprocess.PIPE,
            # It repeats the source code it was given, so nothing is kept.
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            cwd=pairing.workspace(),
            env=environment,
            start_new_session=True,
        )
        try:
            with suppress(BrokenPipeError, ConnectionResetError):
                process.stdin.write(question_prompt(question.id).encode())
                await process.stdin.drain()
            process.stdin.close()
            await _wait_for_end(question, process)
        finally:
            await stop_process(process)

    async def _run_claude(
        self, question: Question, installed: InstalledClient, url: str, environment: dict[str, str]
    ) -> None:
        command = [
            installed.binary,
            *claude_terminal_arguments(url),
            question_prompt(question.id),
        ]
        terminal = await Terminal.start(command, environment, pairing.workspace())
        self._terminals[question.id] = terminal
        try:
            await _wait_for_end(question, terminal.process)
        finally:
            del self._terminals[question.id]
            await terminal.close()


async def _wait_for_end(question: Question, process: asyncio.subprocess.Process) -> None:
    """Wait until the question is over or its client has exited."""

    waits = [asyncio.create_task(wait) for wait in (question.ended.wait(), process.wait())]
    try:
        await asyncio.wait(waits, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for wait in waits:
            wait.cancel()


launcher = DesktopLauncher(questions)
