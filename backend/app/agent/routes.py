"""HTTP endpoint for asking the code agent questions."""

import logging
from typing import Any

from fastapi import APIRouter, HTTPException, status
from pydantic import BaseModel, Field, field_validator

from app.agent.graph import ask_code_agent
from app.paid_api import PaidApiDisabledError, require_paid_api
from app.repositories.names import RepositoryName


logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api", tags=["chat"])


class ChatRequest(BaseModel):
    """Validated request body for the basic chat endpoint."""

    message: str = Field(min_length=1, max_length=10_000)
    repo_name: RepositoryName

    @field_validator("message")
    @classmethod
    def message_must_not_be_blank(cls, value: str) -> str:
        """Trim the message and reject whitespace-only input."""

        stripped = value.strip()
        if not stripped:
            raise ValueError("message must not be blank")
        return stripped


@router.post("/chat")
async def chat(request: ChatRequest) -> dict[str, Any]:
    """Answer a code-graph question with the LangGraph Claude agent, if paid APIs are enabled."""

    try:
        require_paid_api("Chat")
    except PaidApiDisabledError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    try:
        agent_result = await ask_code_agent(
            request.message,
            request.repo_name,
        )
    except Exception as exc:
        logger.exception("Code agent request failed")
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="The code agent could not complete the request",
        ) from exc
    return {
        "response": agent_result.answer,
        "source": agent_result.source.as_dict(),
    }
