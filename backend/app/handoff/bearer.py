"""Identify the paired client behind a request's bearer token."""

from app import pairing
from app.handoff.local_only import Scope, header_values
from app.handoff.questions import Agent


MAX_TOKEN_CHARACTERS = 512


def authenticate_request(scope: Scope) -> Agent | None:
    """Return the client whose pairing token the request carries, if it has one."""

    values = header_values(scope, b"authorization")
    if len(values) != 1:
        return None
    scheme, _, token = values[0].partition(" ")
    token = token.strip()
    if scheme.lower() != "bearer" or not token or len(token) > MAX_TOKEN_CHARACTERS:
        return None
    paired = pairing.authenticate(token)
    return Agent(*paired) if paired else None
