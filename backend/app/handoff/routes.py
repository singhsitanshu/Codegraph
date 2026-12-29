"""HTTP endpoints through which the dashboard hands over a question."""

import base64
import binascii
from collections.abc import Callable, Coroutine
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute
from pydantic import BaseModel, Field, StringConstraints

from app import pairing
from app.config import is_desktop, settings
from app.embeddings import local
from app.handoff.bearer import authenticate_request
from app.handoff.companions import CompanionUnavailable, WrongCode, companions
from app.handoff.desktop import launcher
from app.handoff.questions import (
    QUESTION_SECONDS,
    Agent,
    Client,
    HandoffError,
    QuestionUnavailable,
    TooManyRequests,
    questions,
)
from app.handoff.terminal import MAX_INPUT_BYTES
from app.repositories.names import RepositoryName


class HandoffRoute(APIRoute):
    """Report errors as plain text that never repeats a request's values."""

    def get_route_handler(self) -> Callable[[Request], Coroutine[Any, Any, Response]]:
        handle = super().get_route_handler()

        async def handle_safely(request: Request) -> Response:
            try:
                response = await handle(request)
            except RequestValidationError:
                raise HTTPException(
                    status.HTTP_422_UNPROCESSABLE_CONTENT, "The request is not valid"
                ) from None
            except HandoffError as exc:
                raise HTTPException(_status_code(exc), str(exc)) from None
            response.headers["Cache-Control"] = "no-store"
            return response

        return handle_safely


def _status_code(error: HandoffError) -> int:
    if isinstance(error, TooManyRequests):
        return status.HTTP_429_TOO_MANY_REQUESTS
    if isinstance(error, QuestionUnavailable | CompanionUnavailable | WrongCode):
        return status.HTTP_404_NOT_FOUND
    return status.HTTP_409_CONFLICT


router = APIRouter(prefix="/api/handoff", tags=["handoff"], route_class=HandoffRoute)


def _require_agent(request: Request) -> Agent:
    """Identify the paired client that runs a companion."""

    agent = authenticate_request(request.scope)
    if agent is None:
        raise HTTPException(
            status.HTTP_401_UNAUTHORIZED,
            "A valid pairing token is required",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return agent


PairedAgent = Annotated[Agent, Depends(_require_agent)]
Secret = Annotated[str, StringConstraints(max_length=100)]
# At least the 22 characters that 128 random bits take in base64.
SetupCode = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=22, max_length=100)
]


class HandoffRequest(BaseModel):
    """A question for one paired client about one repository."""

    client: Client
    repo_name: RepositoryName
    message: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=1, max_length=10_000)
    ]
    # Without it the user starts the client, or in the desktop app the server does. A token that no longer works is an
    # error, never a reason to fall back to that.
    launch_token: Secret | None = None


class QuestionReference(BaseModel):
    """A question and the secret that only the page that asked it holds."""

    question_id: Secret
    poll_token: Secret


class TerminalExchange(QuestionReference):
    """The size of the terminal on the page, and what was typed there."""

    cols: Annotated[int, Field(ge=2, le=500)]
    rows: Annotated[int, Field(ge=2, le=200)]
    # Base64, which takes four characters for three bytes.
    input: Annotated[str, StringConstraints(max_length=(MAX_INPUT_BYTES + 2) // 3 * 4)] = ""


class ConnectRequest(BaseModel):
    """The setup code that the user copied from a companion."""

    client: Client
    code: Secret


class CompanionStart(BaseModel):
    """The setup code that a new companion shows to the user."""

    code: SetupCode


class CompanionReference(BaseModel):
    """The secret that only one running companion holds."""

    companion_token: Secret


class CompanionTick(CompanionReference):
    """A sign of life, and the question whose client exited, if one did."""

    exited_id: Secret | None = None


async def _embedding_mode() -> Literal["openai", "local", "lexical"]:
    """Name what can currently compare code by meaning, or ``lexical`` for nothing.

    It says nothing about a repository, which also has to be ingested with it.
    """

    if settings.ENABLE_PAID_API:
        return "openai"
    if settings.ENABLE_LOCAL_EMBEDDINGS and await local.get_local_embedder() is not None:
        return "local"
    return "lexical"


@router.get("/status")
async def read_status() -> dict[str, Any]:
    """Report which clients are paired, the paid API switch and the search mode.

    The desktop app also learns which installed clients can answer a question.
    """

    report: dict[str, Any] = {
        "paired": {
            client: pairing.pairing_id(client) is not None for client in ("codex", "claude")
        },
        "paid_api": settings.ENABLE_PAID_API,
        "embedding_mode": await _embedding_mode(),
    }
    if is_desktop():
        report["desktop_clients"] = await launcher.statuses()
    return report


@router.post("")
async def create_handoff(request: HandoffRequest) -> dict[str, Any]:
    """Store a question for the user's coding agent to answer."""

    if request.launch_token is None and is_desktop():
        question, poll_token = await launcher.create(
            request.client, request.repo_name, request.message
        )
    elif request.launch_token is None:
        question, poll_token = questions.create(
            request.client, request.repo_name, request.message
        )
    else:
        question, poll_token = companions.launch(
            request.client, request.launch_token, request.repo_name, request.message
        )
    return {
        "question_id": question.id,
        "poll_token": poll_token,
        "expires_in": QUESTION_SECONDS,
    }


@router.post("/poll")
async def poll_handoff(reference: QuestionReference) -> dict[str, Any]:
    """Return the answer in the shape of ``/api/chat``, once there is one."""

    answer = questions.poll(reference.question_id, reference.poll_token)
    return {"status": "pending"} if answer is None else {"status": "answered", **answer}


@router.post("/cancel")
async def cancel_handoff(reference: QuestionReference) -> dict[str, str]:
    """Drop a question; its agent can no longer read or answer."""

    questions.cancel(reference.question_id, reference.poll_token)
    return {"status": "cancelled"}


@router.post("/terminal")
async def exchange_terminal(request: TerminalExchange) -> dict[str, str]:
    """Pass on what was typed for a question's client and return what it printed since.

    Only for the terminal that the desktop app shows for Claude Code. It never waits.
    """

    if not is_desktop():
        raise HTTPException(status.HTTP_404_NOT_FOUND)
    try:
        typed = base64.b64decode(request.input, validate=True)
    except (binascii.Error, ValueError):
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT, "The request is not valid"
        ) from None
    question = questions.find_open(request.question_id, request.poll_token)
    printed = launcher.exchange(question, typed, request.cols, request.rows)
    return {"output": base64.b64encode(printed).decode("ascii")}


@router.post("/connect")
async def connect_companion(request: ConnectRequest) -> dict[str, str]:
    """Exchange a companion's setup code for the token that launches questions."""

    return {"launch_token": companions.connect(request.client, request.code.strip())}


@router.post("/companion/start")
async def start_companion(request: CompanionStart, agent: PairedAgent) -> dict[str, str]:
    """Register a companion that waits for the dashboard to connect."""

    return {"companion_token": companions.start(agent, request.code)}


@router.post("/companion/tick")
async def tick_companion(request: CompanionTick, agent: PairedAgent) -> dict[str, str | None]:
    """Tell a companion which question its client should be working on."""

    return {
        "question_id": companions.tick(agent, request.companion_token, request.exited_id)
    }


@router.post("/companion/stop")
async def stop_companion(request: CompanionReference, agent: PairedAgent) -> dict[str, str]:
    """Disconnect a companion."""

    companions.stop(agent, request.companion_token)
    return {"status": "stopped"}
