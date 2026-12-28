"""HTTP endpoints for viewing and deleting repository graphs."""

import os
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, StringConstraints

from app.database.errors import Neo4jFailureDetails
from app.graph.queries import fetch_file_excerpt, fetch_node_code, fetch_repository_names
from app.graph.view import fetch_graph_view
from app.graph.writer import delete_repository_graph
from app.http_errors import neo4j_errors_as_http
from app.repositories.names import RepositoryName


router = APIRouter(prefix="/api", tags=["graph"])

GRAPH_QUERY_FAILURES = Neo4jFailureDetails(
    authentication="Neo4j authentication failed; check backend/.env credentials",
    unavailable="Neo4j is unavailable",
    failure="Neo4j graph query failed",
)
NODE_SOURCE_FAILURES = Neo4jFailureDetails(
    authentication="Neo4j authentication failed; check backend/.env credentials",
    unavailable="Neo4j is unavailable",
    failure="Neo4j node source query failed",
)
REPOSITORY_LIST_FAILURES = Neo4jFailureDetails(
    authentication="Neo4j authentication failed while listing repositories",
    unavailable="Neo4j is unavailable",
    failure="Neo4j repository list query failed",
)
REPOSITORY_DELETION_FAILURES = Neo4jFailureDetails(
    authentication="Neo4j authentication failed during repository deletion",
    unavailable="Neo4j is unavailable during repository deletion",
    failure="Neo4j repository deletion failed",
)


def is_desktop() -> bool:
    """Return whether the desktop app started this process."""

    return os.environ.get("CODEGRAPH_DESKTOP") == "1"


def require_desktop() -> None:
    """Answer 404, as for an unknown route, outside the desktop app."""

    if not is_desktop():
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)


class RepositoryCleanupRequest(BaseModel):
    """Repository graph to remove during browser lifecycle cleanup."""

    repo_name: RepositoryName


NodeId = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
"""Neo4j element ID of a graph node, trimmed and required to be non-blank."""
LineNumber = Annotated[int, Query(ge=1)]


@router.get("/graph")
async def get_graph(
    repo_name: RepositoryName | None = None,
) -> dict[str, list[dict[str, Any]]]:
    """Return one repository graph, or an empty graph without a scope."""

    if repo_name is None:
        return {"nodes": [], "edges": []}

    with neo4j_errors_as_http(GRAPH_QUERY_FAILURES):
        return await fetch_graph_view(repo_name)


@router.get(
    "/desktop/repositories",
    dependencies=[Depends(require_desktop)],
    include_in_schema=False,
)
async def list_desktop_repositories() -> dict[str, list[str]]:
    """List the graphs kept from earlier sessions, most recently built first."""

    with neo4j_errors_as_http(REPOSITORY_LIST_FAILURES):
        return {"repositories": await fetch_repository_names()}


@router.get("/node/{node_id}/code")
async def get_node_code(
    node_id: NodeId,
    repo_name: RepositoryName,
    start_line: LineNumber | None = None,
    end_line: LineNumber | None = None,
) -> dict[str, str]:
    """Return a definition's source, or the given line range of a file.

    ``node_id`` names a File when a line range is given and a definition
    otherwise. Both line numbers are inclusive and must be given together.
    """

    if (start_line is None) != (end_line is None):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="start_line and end_line must be given together",
        )
    if start_line is not None and end_line < start_line:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="end_line must not be before start_line",
        )

    with neo4j_errors_as_http(NODE_SOURCE_FAILURES):
        if start_line is None:
            source = await fetch_node_code(node_id, repo_name)
        else:
            source = await fetch_file_excerpt(node_id, repo_name, start_line, end_line)

    if source is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=(
                "Source code was not found for this definition"
                if start_line is None
                else "Source code was not found for these lines of this file"
            ),
        )
    return source


async def _delete_repository_scope(repo_name: str) -> dict[str, str]:
    """Delete one validated scope and map Neo4j failures to API errors."""

    with neo4j_errors_as_http(REPOSITORY_DELETION_FAILURES):
        await delete_repository_graph(repo_name)
    return {"status": "success", "repo_name": repo_name}


@router.delete("/repo")
async def cleanup_repository(request: RepositoryCleanupRequest) -> dict[str, str]:
    """Delete the active graph from a browser unload keepalive request.

    The desktop app keeps its graphs when its window closes, so it refuses.
    """

    if is_desktop():
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="The desktop app keeps repository graphs when it closes",
        )
    return await _delete_repository_scope(request.repo_name)


@router.delete("/repositories/{repo_name:path}")
async def delete_repository(repo_name: RepositoryName) -> dict[str, str]:
    """Permanently delete one repository-scoped graph from Neo4j."""

    return await _delete_repository_scope(repo_name)
