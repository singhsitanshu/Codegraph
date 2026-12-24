"""Translation of Neo4j failures into HTTP errors, shared by route modules."""

from collections.abc import Iterator
from contextlib import contextmanager

from fastapi import HTTPException, status

from app.database.errors import NEO4J_ERRORS, Neo4jFailureDetails, is_neo4j_unavailable


@contextmanager
def neo4j_errors_as_http(details: Neo4jFailureDetails) -> Iterator[None]:
    """Translate Neo4j failures raised in the block into API errors."""

    try:
        yield
    except NEO4J_ERRORS as exc:
        status_code = (
            status.HTTP_503_SERVICE_UNAVAILABLE
            if is_neo4j_unavailable(exc)
            else status.HTTP_500_INTERNAL_SERVER_ERROR
        )
        raise HTTPException(
            status_code=status_code,
            detail=details.describe(exc),
        ) from exc
