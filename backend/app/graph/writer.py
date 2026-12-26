"""Neo4j persistence operations for parsed source-code relationships.

Functions are keyed by the deterministic CG-002A ``entity_id`` rather than by
their simple names, so same-named definitions in different files, classes, or
lexical scopes remain separate graph nodes. Callers pass ready records; this
module only runs repository-scoped queries.
"""

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from time import monotonic
from typing import Any

from neo4j import AsyncSession
from neo4j.exceptions import DriverError, Neo4jError

from app.database.driver import get_neo4j_driver
from app.graph.repository_lock import repository_write_lock


# Cap records per transaction to limit transaction size and commit round trips.
DEFAULT_BATCH_SIZE = 512
DELETE_BATCH_SIZE = 1000
DELETE_RETRY_WINDOW = 30.0

DELETE_REPOSITORY_QUERY = f"""
MATCH (node)
WHERE (node:Repository OR node:File OR node:Function OR node:ExternalFunction
       OR node:Community)
  AND node.repo_name = $repo_name
CALL (node) {{ DETACH DELETE node }} IN TRANSACTIONS OF {DELETE_BATCH_SIZE} ROWS
"""

DELETE_ALL_REPOSITORY_GRAPHS_QUERY = f"""
MATCH (node)
WHERE node.repo_name IS NOT NULL
CALL (node) {{ DETACH DELETE node }} IN TRANSACTIONS OF {DELETE_BATCH_SIZE} ROWS
"""

FETCH_EXISTING_DEFINITIONS_QUERY = """
MATCH (fn:Function {repo_name: $repo_name})
WHERE fn.entity_id IS NOT NULL
  AND NOT fn.file_path IN $paths
RETURN fn.entity_id AS entity_id,
       fn.file_path AS file_path,
       fn.start_line AS start_line,
       fn.start_column AS start_column
"""

FETCH_FILE_SYMBOLS_QUERY = """
MATCH (file:File {repo_name: $repo_name})
WHERE NOT file.path IN $paths
RETURN file.path AS path,
       file.symbols AS symbols
"""

DELETE_FILES_QUERY = """
MATCH (file:File {repo_name: $repo_name})
WHERE file.path IN $paths
DETACH DELETE file
"""

DELETE_STALE_FUNCTIONS_QUERY = """
MATCH (fn:Function {repo_name: $repo_name})
WHERE fn.file_path IN $paths
  AND (fn.entity_id IS NULL OR NOT fn.entity_id IN $entity_ids)
DETACH DELETE fn
"""

DELETE_OUTGOING_CALLS_QUERY = """
MATCH (fn:Function {repo_name: $repo_name})-[call:CALLS]->()
WHERE fn.file_path IN $paths
DELETE call
"""

DELETE_ORPHAN_EXTERNAL_FUNCTIONS_QUERY = """
MATCH (external:ExternalFunction {repo_name: $repo_name})
WHERE NOT ()-[:CALLS]->(external)
DETACH DELETE external
"""

MERGE_FILES_QUERY = """
UNWIND $batch AS file
MERGE (repository:Repository {repo_name: $repo_name})
ON CREATE SET repository.name = $repo_name
MERGE (f:File {path: file.path, repo_name: $repo_name})
SET f.updated_at = datetime(),
    f.symbols = file.symbols
MERGE (repository)-[:CONTAINS]->(f)
"""

MERGE_REPOSITORY_TOKENS_QUERY = """
MERGE (repository:Repository {repo_name: $repo_name})
SET repository.name = $repo_name,
    repository.total_tokens = $total_tokens,
    repository.tokenizer_model = $tokenizer_model,
    repository.tokens_updated_at = datetime()
"""

MERGE_FUNCTIONS_QUERY = """
UNWIND $batch AS func
MATCH (f:File {path: func.file_path, repo_name: $repo_name})
MERGE (fn:Function {entity_id: func.entity_id, repo_name: $repo_name})
SET fn.name = func.name,
    fn.qualified_name = func.qualified_name,
    fn.file = func.file_path,
    fn.file_path = func.file_path,
    fn.language = func.language,
    fn.signature = func.signature,
    fn.definition_discriminator = func.definition_discriminator,
    fn.start_line = func.start_line,
    fn.end_line = func.end_line,
    fn.start_column = func.start_column,
    fn.end_column = func.end_column,
    fn.raw_code = func.raw_code,
    fn.ambiguous_calls = func.ambiguous_calls,
    fn.embedding = func.embedding,
    fn.external = false,
    fn.is_external = false
MERGE (f)-[:DEFINES]->(fn)
"""

MERGE_CALLS_QUERY = """
UNWIND $batch AS call
MATCH (caller:Function {entity_id: call.caller_id, repo_name: $repo_name})
MATCH (target:Function {entity_id: call.target_id, repo_name: $repo_name})
MERGE (caller)-[relationship:CALLS]->(target)
SET relationship.resolution = call.resolution,
    relationship.call_count = call.call_count,
    relationship.source_file = call.file_path,
    relationship.inferred_from_file_scope = false
"""

MERGE_EXTERNAL_CALLS_QUERY = """
UNWIND $batch AS call
MATCH (caller:Function {entity_id: call.caller_id, repo_name: $repo_name})
MERGE (target:ExternalFunction {name: call.target_name, repo_name: $repo_name})
ON CREATE SET target.external = true,
              target.is_external = true
MERGE (caller)-[relationship:CALLS]->(target)
SET relationship.resolution = 'external',
    relationship.call_count = call.call_count,
    relationship.source_file = call.file_path,
    relationship.inferred_from_file_scope = false
"""


class _Batch(list[dict[str, Any]]):
    """A query batch with a short ``repr``.

    The driver formats query parameters even when debug logging is disabled.
    Show the count without formatting each record and its embedding.
    """

    def __repr__(self) -> str:
        return f"<{len(self)} records>"


async def _delete_in_batches(
    session: AsyncSession, query: str, **parameters: Any
) -> None:
    # CALL ... IN TRANSACTIONS commits each batch and requires auto-commit.
    deadline = None
    delay = 0.1
    while True:
        try:
            result = await session.run(query, **parameters)
            await result.consume()
            return
        except (DriverError, Neo4jError) as exc:
            if not exc.is_retryable():
                raise
            now = monotonic()
            if deadline is None:
                deadline = now + DELETE_RETRY_WINDOW
            remaining = deadline - now
            if remaining <= 0:
                raise
            # Committed batches are already gone, so the delete can safely run again.
            await asyncio.sleep(min(delay, remaining))
            delay = min(2 * delay, 5.0)


class RepositoryGraphWriter:
    """Repository-scoped graph writes that share one Neo4j session.

    Batch write methods write the records they are given in one transaction,
    so callers choose the batch size. Repository deletion commits each batch.
    """

    def __init__(self, session: AsyncSession, repo_name: str) -> None:
        self._session = session
        self._repo_name = repo_name

    async def _write(
        self,
        query: str,
        batch: list[dict[str, Any]] | None = None,
        **parameters: Any,
    ) -> None:
        async def execute(transaction: Any) -> None:
            arguments: dict[str, Any] = {"repo_name": self._repo_name}
            if batch is not None:
                arguments["batch"] = _Batch(batch)
            arguments.update(parameters)
            result = await transaction.run(query, **arguments)
            await result.consume()

        await self._session.execute_write(execute)

    async def delete_repository(self) -> None:
        """Remove every node of the repository, including communities."""

        await _delete_in_batches(
            self._session, DELETE_REPOSITORY_QUERY, repo_name=self._repo_name
        )

    async def fetch_definitions_outside(
        self,
        paths: list[str],
    ) -> list[dict[str, Any]]:
        """Return the identity and position of stored functions not in ``paths``."""

        result = await self._session.run(
            FETCH_EXISTING_DEFINITIONS_QUERY,
            repo_name=self._repo_name,
            paths=paths,
        )
        return [
            record
            for record in await result.data()
            if all(isinstance(record.get(key), str) for key in ("entity_id", "file_path"))
        ]

    async def fetch_file_symbols_outside(self, paths: list[str]) -> list[dict[str, Any]]:
        """Return the stored symbols of every file not in ``paths``.

        ``symbols`` is ``None`` for files written before symbols were stored.
        """

        result = await self._session.run(
            FETCH_FILE_SYMBOLS_QUERY,
            repo_name=self._repo_name,
            paths=paths,
        )
        return await result.data()

    async def store_token_baseline(
        self,
        total_tokens: int,
        tokenizer_model: str,
    ) -> None:
        """Record the full-source token count on the Repository node."""

        await self._write(
            MERGE_REPOSITORY_TOKENS_QUERY,
            total_tokens=total_tokens,
            tokenizer_model=tokenizer_model,
        )

    async def delete_files(self, paths: list[str]) -> None:
        """Remove File nodes for ``paths``."""

        await self._write(DELETE_FILES_QUERY, paths=paths)

    async def delete_stale_functions(
        self,
        paths: list[str],
        keep_entity_ids: list[str],
    ) -> None:
        """Remove functions in ``paths`` whose identity is not kept."""

        await self._write(
            DELETE_STALE_FUNCTIONS_QUERY,
            paths=paths,
            entity_ids=keep_entity_ids,
        )

    async def delete_outgoing_calls(self, paths: list[str]) -> None:
        """Remove CALLS edges leaving functions in ``paths``."""

        await self._write(DELETE_OUTGOING_CALLS_QUERY, paths=paths)

    async def write_files(self, batch: list[dict[str, Any]]) -> None:
        """Merge File records under the repository."""

        await self._write(MERGE_FILES_QUERY, batch)

    async def write_functions(self, batch: list[dict[str, Any]]) -> None:
        """Merge embedded Function records under their defining files."""

        await self._write(MERGE_FUNCTIONS_QUERY, batch)

    async def write_calls(self, batch: list[dict[str, Any]]) -> None:
        """Merge resolved Function-to-Function CALLS edges."""

        await self._write(MERGE_CALLS_QUERY, batch)

    async def write_external_calls(self, batch: list[dict[str, Any]]) -> None:
        """Merge CALLS edges to ExternalFunction nodes."""

        await self._write(MERGE_EXTERNAL_CALLS_QUERY, batch)

    async def delete_orphan_external_functions(self) -> None:
        """Remove ExternalFunction nodes that nothing calls any more."""

        await self._write(DELETE_ORPHAN_EXTERNAL_FUNCTIONS_QUERY)


@asynccontextmanager
async def open_repository_graph_writer(
    repo_name: str,
) -> AsyncIterator[RepositoryGraphWriter]:
    """Open one session for a sequence of writes to ``repo_name``'s graph."""

    async with get_neo4j_driver().session() as session:
        yield RepositoryGraphWriter(session, repo_name)


async def delete_repository_graph(repo_name: str) -> None:
    """Delete one repository's graph once no other write to it is running."""

    async with (
        repository_write_lock(repo_name),
        open_repository_graph_writer(repo_name) as graph,
    ):
        await graph.delete_repository()


async def delete_all_repository_graphs() -> None:
    """Delete repository-scoped nodes left behind by prior app sessions."""

    async with get_neo4j_driver().session() as session:
        await _delete_in_batches(session, DELETE_ALL_REPOSITORY_GRAPHS_QUERY)
