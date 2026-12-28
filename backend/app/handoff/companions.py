"""Companions: the local programs that launch a client for a question.

A companion runs in the user's terminal and proves itself with the client's
pairing token. The user copies its setup code into the dashboard once, and the
dashboard gets a launch token in exchange. A question created with that token
is announced to the companion, which starts the client for it, once the page
that asked has polled. Otherwise a page that closed while asking would leave a
session behind that nobody waits for.

A question is launched once. When its client exits or the companion goes away,
the question fails; it is never launched again or left for a manual handoff.
Like questions, companions live in this process and change only on its event
loop, without awaiting.
"""

import hmac
import secrets
import time
from collections import deque
from dataclasses import dataclass, field

from app import pairing
from app.handoff.questions import (
    Agent,
    Client,
    HandoffError,
    HandoffQuestions,
    Question,
    TooManyRequests,
    hash_token,
    questions,
)


CODE_SECONDS = 5 * 60
HEARTBEAT_SECONDS = 10
"""How long a companion may stay silent. It is expected every second."""
MAX_WRONG_CODES = 10
WRONG_CODE_SECONDS = 60


class LaunchRefused(HandoffError):
    """The question cannot be launched, or its companion is already in use."""


class CompanionUnavailable(HandoffError):
    """The companion is unknown, was stopped, or was silent for too long."""

    def __init__(self) -> None:
        super().__init__("This companion is no longer connected")


class WrongCode(HandoffError):
    """The setup code is wrong, used or expired."""

    def __init__(self) -> None:
        super().__init__("The setup code is wrong, was already used or has expired")


@dataclass(slots=True, eq=False)
class Companion:
    """One running companion, bound to one pairing of one client."""

    agent: Agent
    token_hash: bytes
    code_hash: bytes | None
    """Cleared when the code is used."""
    launch_token_hash: bytes | None = None
    question: Question | None = None
    stopped: bool = False
    started_at: float = field(default_factory=time.monotonic)
    seen_at: float = field(default_factory=time.monotonic)

    def is_connected(self) -> bool:
        """Report whether it still runs. Once this is false, it stays false."""

        if (
            time.monotonic() - self.seen_at > HEARTBEAT_SECONDS
            or pairing.pairing_id(self.agent.client) != self.agent.pairing_hash
        ):
            self.stopped = True
        return not self.stopped


def _matches(expected: bytes | None, token: str) -> bool:
    return expected is not None and hmac.compare_digest(expected, hash_token(token))


class Companions:
    """The connected companions, at most one for each client."""

    def __init__(self, questions: HandoffQuestions) -> None:
        self._questions = questions
        self._companions: dict[str, Companion] = {}
        self._wrong_codes: deque[float] = deque(maxlen=MAX_WRONG_CODES)

    def start(self, agent: Agent, code: str) -> str:
        """Connect a companion and return the secret it identifies itself with."""

        if self._connected(agent.client) is not None:
            raise LaunchRefused(f"A companion for {agent.client} is already connected")
        token = secrets.token_urlsafe(32)
        self._companions[agent.client] = Companion(agent, hash_token(token), hash_token(code))
        return token

    def connect(self, client: Client, code: str) -> str:
        """Exchange a setup code, which works once, for a launch token."""

        now = time.monotonic()
        if (
            len(self._wrong_codes) == MAX_WRONG_CODES
            and now - self._wrong_codes[0] < WRONG_CODE_SECONDS
        ):
            raise TooManyRequests("Too many wrong setup codes; wait a minute and try again")
        companion = self._connected(client)
        if (
            companion is None
            or now - companion.started_at > CODE_SECONDS
            or not _matches(companion.code_hash, code)
        ):
            self._wrong_codes.append(now)
            raise WrongCode
        companion.code_hash = None
        launch_token = secrets.token_urlsafe(32)
        companion.launch_token_hash = hash_token(launch_token)
        return launch_token

    def launch(
        self, client: Client, launch_token: str, repo_name: str, message: str
    ) -> tuple[Question, str]:
        """Create a question for the companion to launch its client for."""

        self._questions.remove_expired()
        companion = self._connected(client)
        if companion is None or not _matches(companion.launch_token_hash, launch_token):
            raise LaunchRefused("The companion is not connected; connect it again")
        if companion.question is not None and companion.question.is_open:
            raise LaunchRefused("The companion is still working on another question")
        question, poll_token = self._questions.create(
            client, repo_name, message, is_connected=companion.is_connected
        )
        companion.question = question
        return question, poll_token

    def tick(self, agent: Agent, token: str, exited_id: str | None) -> str | None:
        """Keep a companion connected and return the question it should work on."""

        companion = self._find(agent, token)
        companion.seen_at = time.monotonic()
        self._questions.remove_expired()
        question = companion.question
        if question is None:
            return None
        if question.id == exited_id:
            question.fail("The client closed before it submitted an answer")
        if not question.is_open:
            companion.question = None
            return None
        return question.id if question.confirmed else None

    def stop(self, agent: Agent, token: str) -> None:
        """Disconnect a companion, failing the question it was working on."""

        companion = self._find(agent, token)
        companion.stopped = True
        del self._companions[agent.client]
        self._questions.remove_expired()

    def remove_disconnected(self) -> None:
        for client in list(self._companions):
            self._connected(client)

    def clear(self) -> None:
        for companion in self._companions.values():
            companion.stopped = True
        self._companions.clear()
        self._wrong_codes.clear()

    def _connected(self, client: str) -> Companion | None:
        companion = self._companions.get(client)
        if companion is not None and not companion.is_connected():
            del self._companions[client]
            return None
        return companion

    def _find(self, agent: Agent, token: str) -> Companion:
        companion = self._connected(agent.client)
        if (
            companion is None
            or companion.agent != agent
            or not _matches(companion.token_hash, token)
        ):
            raise CompanionUnavailable
        return companion


companions = Companions(questions)
