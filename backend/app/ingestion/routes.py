"""HTTP endpoint that streams on-demand repository ingestion as NDJSON."""

import json
from collections.abc import AsyncIterator
from contextlib import aclosing

from fastapi import APIRouter
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from app.ingestion import ingestion_progress
from app.ingestion.repository_ingestion import (
    IngestionComplete,
    IngestionFailed,
    RepositoryIngestionEvent,
    ingest_github_repository,
)
from app.repositories.names import GitHubRepository, GitHubRepositoryUrl


router = APIRouter(prefix="/api", tags=["ingestion"])


class IngestRepositoryRequest(BaseModel):
    """GitHub repository requested for on-demand graph ingestion."""

    repository: GitHubRepositoryUrl = Field(alias="url")


def _ndjson_record(**payload: object) -> str:
    """Serialize one newline-delimited JSON progress record."""

    return json.dumps(payload, separators=(",", ":")) + "\n"


def _ingestion_record(event: RepositoryIngestionEvent) -> str:
    """Serialize one repository ingestion event as an NDJSON record."""

    if isinstance(event, IngestionComplete):
        return _ndjson_record(
            status="Repository ingestion complete.",
            progress=ingestion_progress.COMPLETE,
            repo_name=event.repo_name,
            total_repo_tokens=event.total_repo_tokens,
        )
    if isinstance(event, IngestionFailed):
        return _ndjson_record(
            status="Repository ingestion failed.",
            progress=event.progress,
            error=event.error,
        )
    return _ndjson_record(status=event.status, progress=event.progress)


async def stream_repository_ingestion(
    repository: GitHubRepository,
) -> AsyncIterator[str]:
    """Stream repository ingestion as NDJSON progress records."""

    async with aclosing(ingest_github_repository(repository)) as events:
        async for event in events:
            yield _ingestion_record(event)


@router.post("/ingest-repo")
async def ingest_repository(
    request: IngestRepositoryRequest,
) -> StreamingResponse:
    """Stream progress while ingesting a public GitHub repository."""

    return StreamingResponse(
        stream_repository_ingestion(request.repository),
        media_type="application/x-ndjson",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
        },
    )
