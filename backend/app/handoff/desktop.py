"""Answer a dashboard question in the desktop app, without pairing a client first.

The user asks for each question, and its client starts once the page has polled.
Codex runs in the background without a shell. Claude Code runs as itself in a
terminal that the page shows, where the user answers whatever it asks. Either one
gets a token that reaches only its own question and ends with it, and is stopped as
soon as the question is answered, cancelled or expired, or the app quits.
"""

import asyncio
import json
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
    claude_question_prompt,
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

LAST_OUTPUT_SECONDS = 1
"""How long the page has to collect what a client printed before it exited."""
_EXIT_CHECK_SECONDS = 0.05
_MAX_EVENT_BYTES = 64 * 1024

_CLIENTS: tuple[Client, ...] = ("codex", "claude")
_SIGN_IN = {
    "codex": "Run `codex login` in Terminal and sign in with ChatGPT",
    "claude": "Run `claude auth login` in Terminal and sign in with your Claude subscription",
}


# What Codex says when it gives up, and what to tell the user instead. Its own
# words can quote the request, so they are never passed on.
_CODEX_FAILURES = (
    (
        ("usage limit",),
        "Codex has reached the usage limit of your ChatGPT plan. Try again later",
    ),
    (
        ("401 unauthorized", "access token could not be refreshed", "sign in again"),
        f"Codex needs you to sign in again. {_SIGN_IN['codex']}",
    ),
    (
        ("high demand", "stream disconnected", "error sending request", "timed out", "status 5"),
        "Codex could not reach OpenAI. Check your connection, then ask again",
    ),
)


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
        try:
            refusal = await self._recheck(question, installed)
            if refusal is not None:
                question.fail(refusal)
            if not question.is_open:
                return
            url = f"http://127.0.0.1:{os.environ['CODEGRAPH_PORT']}/mcp"
            reason = await answer(question, installed, url, environment)
            if question.is_open:
                question.fail(reason or await self._describe_exit(installed.client))
        except Exception as exc:
            # The error itself may quote the command.
            logger.error("%s could not run: %s", name, type(exc).__name__)
            question.fail(f"{name} could not be started. Try again")

    async def _recheck(self, question: Question, installed: InstalledClient) -> str | None:
        """Check the client again just before it starts, and return why it must not.

        The page can poll long after it asked. Stops checking if the question ends.
        """

        client = installed.client
        check = asyncio.create_task(require_ready(client))
        ended = asyncio.create_task(question.ended.wait())
        try:
            await asyncio.wait((check, ended), return_when=asyncio.FIRST_COMPLETED)
            if not question.is_open:
                return None
            current = await check
        except ClientNotReady as exc:
            self._statuses[client] = (time.monotonic(), exc.status)
            return _refusal(client, exc.status)
        finally:
            check.cancel()
            ended.cancel()
            # Also waits until the command it ran is stopped.
            await asyncio.gather(check, ended, return_exceptions=True)
        if current != installed:
            return f"{CLIENT_NAMES[client]} or its sign-in changed. Ask again"
        return None

    async def _describe_exit(self, client: Client) -> str:
        """Say what to do about a client that exited without an answer or a reason."""

        # The sign-in may have ended since the question was asked.
        status = await client_status(client)
        self._statuses[client] = (time.monotonic(), status)
        if status in ("missing", "signed_out", "unsupported"):
            return _refusal(client, status)
        return (
            f"{CLIENT_NAMES[client]} closed before it submitted an answer. Ask again. If it "
            f"keeps closing, run `{client}` in Terminal to see why"
        )

    async def _run_codex(
        self, question: Question, installed: InstalledClient, url: str, environment: dict[str, str]
    ) -> str | None:
        process = await asyncio.create_subprocess_exec(
            installed.binary,
            *codex_exec_arguments(url, installed.credential_store or "file"),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            cwd=pairing.workspace(),
            env=environment,
            start_new_session=True,
        )
        failure = asyncio.create_task(_read_codex_failure(process.stdout))
        try:
            with suppress(BrokenPipeError, ConnectionResetError):
                process.stdin.write(question_prompt(question.id).encode())
                await process.stdin.drain()
            process.stdin.close()
            await _wait_for_end(question, process)
        finally:
            # Something it started could otherwise keep its output open.
            await stop_process(process)
        return await failure

    async def _run_claude(
        self, question: Question, installed: InstalledClient, url: str, environment: dict[str, str]
    ) -> str | None:
        command = [
            installed.binary,
            *claude_terminal_arguments(url),
            claude_question_prompt(question.id),
        ]
        # Claude Code otherwise records context and tool results in its transcript.
        environment = {**environment, "CLAUDE_CODE_SKIP_PROMPT_HISTORY": "1"}
        terminal = await Terminal.start(command, environment, pairing.workspace())
        self._terminals[question.id] = terminal
        try:
            await _wait_for_end(question, terminal.process)
            deadline = time.monotonic() + LAST_OUTPUT_SECONDS
            while question.is_open and terminal.has_output() and time.monotonic() < deadline:
                await asyncio.sleep(_EXIT_CHECK_SECONDS)
        finally:
            del self._terminals[question.id]
            await terminal.close()
        return None


async def _wait_for_end(question: Question, process: asyncio.subprocess.Process) -> None:
    """Wait until the question is over or its client has exited."""

    # Not process.wait(), which can also wait for the end of the output.
    while question.is_open and process.returncode is None:
        with suppress(TimeoutError):
            await asyncio.wait_for(question.ended.wait(), _EXIT_CHECK_SECONDS)


async def _read_codex_failure(output: asyncio.StreamReader) -> str | None:
    """Read Codex's events to the end and return the reason to show if it gave up.

    The events repeat source code and answers. Nothing else of them is kept.
    """

    reason = None
    line = b""
    while chunk := await output.read(_MAX_EVENT_BYTES):
        *lines, rest = (line + chunk).split(b"\n")
        for event in lines:
            reason = _codex_failure(event) or reason
        # A longer event is no failure. What is left of it is not JSON either.
        line = rest if len(rest) <= _MAX_EVENT_BYTES else b""
    return reason


def _codex_failure(event: bytes) -> str | None:
    if not event.startswith(b'{"type":"turn.failed"'):
        return None
    try:
        message = json.loads(event)["error"]["message"].lower()
    except (ValueError, KeyError, TypeError, AttributeError):
        return None
    return next(
        (advice for words, advice in _CODEX_FAILURES if any(word in message for word in words)),
        None,
    )


launcher = DesktopLauncher(questions)
