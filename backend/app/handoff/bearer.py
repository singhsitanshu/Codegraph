"""Identify the client behind a request's bearer token."""

from app import pairing
from app.handoff.local_only import Scope, header_values
from app.handoff.questions import Agent, questions


MAX_TOKEN_CHARACTERS = 512


def _bearer_token(scope: Scope) -> str | None:
    values = header_values(scope, b"authorization")
    if len(values) != 1:
        return None
    scheme, _, token = values[0].partition(" ")
    token = token.strip()
    if scheme.lower() != "bearer" or not token or len(token) > MAX_TOKEN_CHARACTERS:
        return None
    return token


def authenticate_request(scope: Scope) -> Agent | None:
    """Return the client whose pairing token the request carries, if it has one."""

    token = _bearer_token(scope)
    paired = pairing.authenticate(token) if token else None
    return Agent(*paired) if paired else None


def authenticate_question(scope: Scope) -> Agent | None:
    """Return the client that the desktop app gave this token for one question."""

    token = _bearer_token(scope)
    return questions.authenticate(token) if token else None
