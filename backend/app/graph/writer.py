"""Neo4j persistence operations for parsed source-code relationships.

Functions are keyed by the deterministic CG-002A ``entity_id`` rather than by
their simple names, so same-named definitions in different files, classes, or
lexical scopes remain separate graph nodes. Module-level variables and class
attributes are keyed the same way as ``Variable`` nodes, which their file
``DECLARES``; the dashboard graph and clustering read only ``DEFINES``. Callers pass ready records; this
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
       OR node:Community OR node:Variable)
  AND node.repo_name = $repo_name
CALL (node) {{ DETACH DELETE node }} IN TRANSACTIONS OF {DELETE_BATCH_SIZE} ROWS
"""

DELETE_ALL_REPOSITORY_GRAPHS_QUERY = f"""
MATCH (node)
WHERE node.repo_name IS NOT NULL
CALL (node) {{ DETACH DELETE node }} IN TRANSACTIONS OF {DELETE_BATCH_SIZE} ROWS
"""

FETCH_EXISTING_DEFINITIONS_QUERY = """
UNWIND $paths AS path
MATCH (fn:Function {repo_name: $repo_name, file_path: path})
WHERE fn.entity_id IS NOT NULL
RETURN fn.entity_id AS entity_id,
       fn.file_path AS file_path,
       fn.start_line AS start_line,
       fn.start_column AS start_column
"""

# A positive format marks readable symbols. Its negative marks a failed check.
FETCH_FILE_PATHS_QUERY = """
MATCH (file:File {repo_name: $repo_name})
WHERE NOT file.path IN $paths
RETURN file.path AS path,
       file.symbols_checked_format = $symbols_format AND file.symbols IS NOT NULL AS readable,
       CASE WHEN NOT coalesce(abs(file.symbols_checked_format) = $symbols_format, false)
            THEN file.symbols END AS unchecked_symbols
"""

FETCH_FILE_SYMBOLS_QUERY = """
UNWIND $paths AS path
MATCH (file:File {repo_name: $repo_name, path: path})
RETURN file.path AS path,
       file.symbols AS symbols
"""

STORE_SYMBOL_CHECKS_QUERY = """
UNWIND $batch AS checked
MATCH (file:File {repo_name: $repo_name, path: checked.path})
SET file.symbols_checked_format = checked.format
"""

# What community detection sees of these files: their functions and whom they call.
FETCH_CLUSTERED_STRUCTURE_QUERY = """
UNWIND $paths AS path
MATCH (fn:Function {repo_name: $repo_name, file_path: path})
OPTIONAL MATCH (fn)-[:CALLS]->(target)
WHERE target.repo_name = $repo_name
RETURN fn.entity_id AS entity_id,
       fn.qualified_name AS qualified_name,
       [t IN collect(target) | [t:Function,
           CASE WHEN t:Function THEN t.entity_id ELSE t.name END]] AS targets
"""

INVALIDATE_COMMUNITIES_QUERY = """
MATCH (repository:Repository {repo_name: $repo_name})
WITH repository, coalesce(repository.communities_current, false) AS was_current
SET repository.communities_current = false,
    repository.local_embedding_version = null
RETURN was_current
"""

SET_COMMUNITIES_CURRENT_QUERY = """
MATCH (repository:Repository {repo_name: $repo_name})
SET repository.communities_current = $current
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

DELETE_STALE_VARIABLES_QUERY = """
MATCH (variable:Variable {repo_name: $repo_name})
WHERE variable.file_path IN $paths
  AND NOT variable.entity_id IN $entity_ids
DETACH DELETE variable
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
ON CREATE SET repository.name = $repo_name, repository.communities_current = false
MERGE (f:File {path: file.path, repo_name: $repo_name})
SET f.updated_at = datetime(),
    f.source_text = file.source_text,
    f.symbols = file.symbols,
    f.symbols_checked_format = file.symbols_checked_format
MERGE (repository)-[:CONTAINS]->(f)
"""

MERGE_REPOSITORY_TOKENS_QUERY = """
MERGE (repository:Repository {repo_name: $repo_name})
SET repository.name = $repo_name,
    repository.communities_current = false,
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
    fn.local_embedding = null,
    fn.local_embedding_version = null,
    fn.external = false,
    fn.is_external = false
MERGE (f)-[:DEFINES]->(fn)
"""

HAS_FUNCTIONS_WITHOUT_EMBEDDING_QUERY = """
RETURN EXISTS {
    MATCH (fn:Function {repo_name: $repo_name})
    WHERE fn.embedding IS NULL AND NOT fn.file_path IN $paths
} AS found
"""

FETCH_LOCALLY_UNEMBEDDED_QUERY = """
MATCH (fn:Function {repo_name: $repo_name})
WHERE fn.local_embedding IS NULL OR coalesce(fn.local_embedding_version, '') <> $version
RETURN elementId(fn) AS node_id
ORDER BY fn.file_path, fn.start_line, fn.start_column
"""

FETCH_FUNCTION_SOURCES_QUERY = """
MATCH (fn:Function)
WHERE elementId(fn) IN $node_ids AND fn.repo_name = $repo_name
RETURN elementId(fn) AS node_id,
       fn.name AS name,
       coalesce(fn.qualified_name, fn.name) AS qualified_name,
       fn.file_path AS file_path,
       fn.language AS language,
       coalesce(fn.signature, '') AS signature,
       coalesce(fn.raw_code, '') AS raw_code
"""

STORE_LOCAL_EMBEDDINGS_QUERY = """
UNWIND $batch AS item
MATCH (fn:Function)
WHERE elementId(fn) = item.node_id AND fn.repo_name = $repo_name
SET fn.local_embedding = item.embedding,
    fn.local_embedding_version = $version
"""

# Search uses local embeddings only while the repository names their version, so
# that must never be set while a function is missing or was embedded differently.
ACTIVATE_LOCAL_EMBEDDINGS_QUERY = """
MATCH (repository:Repository {repo_name: $repo_name})
WHERE NOT EXISTS {
    MATCH (fn:Function {repo_name: $repo_name})
    WHERE fn.local_embedding IS NULL OR coalesce(fn.local_embedding_version, '') <> $version
}
SET repository.local_embedding_version = $version
"""

CLEAR_EMBEDDINGS_QUERY = f"""
MATCH (fn:Function {{repo_name: $repo_name}})
WHERE fn.embedding IS NOT NULL
CALL (fn) {{ REMOVE fn.embedding }} IN TRANSACTIONS OF {DELETE_BATCH_SIZE} ROWS
"""

MERGE_VARIABLES_QUERY = """
UNWIND $batch AS item
MATCH (f:File {path: item.file_path, repo_name: $repo_name})
MERGE (variable:Variable {entity_id: item.entity_id, repo_name: $repo_name})
SET variable.name = item.name,
    variable.qualified_name = item.qualified_name,
    variable.kind = item.kind,
    variable.file_path = item.file_path,
    variable.language = item.language,
    variable.start_line = item.start_line,
    variable.end_line = item.end_line,
    variable.start_column = item.start_column,
    variable.end_column = item.end_column,
    variable.raw_code = item.raw_code
MERGE (f)-[:DECLARES]->(variable)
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

    async def _read(self, query: str, **parameters: Any) -> list[dict[str, Any]]:
        result = await self._session.run(query, repo_name=self._repo_name, **parameters)
        return await result.data()

    async def fetch_definitions(self, paths: list[str]) -> list[dict[str, Any]]:
        """Return the identity and position of the stored functions in ``paths``."""

        return [
            record
            for record in await self._read(FETCH_EXISTING_DEFINITIONS_QUERY, paths=paths)
            if all(isinstance(record.get(key), str) for key in ("entity_id", "file_path"))
        ]

    async def fetch_file_paths_outside(
        self, paths: list[str], symbols_format: int
    ) -> list[dict[str, Any]]:
        """Return the other files' paths and any symbols not yet format-checked."""

        return await self._read(
            FETCH_FILE_PATHS_QUERY, paths=paths, symbols_format=symbols_format
        )

    async def fetch_file_symbols(self, paths: list[str]) -> list[dict[str, Any]]:
        """Return the stored symbols of ``paths``."""

        return await self._read(FETCH_FILE_SYMBOLS_QUERY, paths=paths)

    async def store_symbol_checks(self, batch: list[dict[str, Any]]) -> None:
        """Record which stored symbols were readable for the requested format."""

        await self._write(STORE_SYMBOL_CHECKS_QUERY, batch)

    async def fetch_clustered_structure(self, paths: list[str]) -> list[dict[str, Any]]:
        """Return the functions stored for ``paths`` and the targets each one calls."""

        return await self._read(FETCH_CLUSTERED_STRUCTURE_QUERY, paths=paths)

    async def invalidate_communities(self) -> bool:
        """Clear the flag and return whether the communities were current.

        Local embeddings stop being searched as well, until they are complete again.
        """

        async def invalidate(transaction: Any) -> bool:
            result = await transaction.run(INVALIDATE_COMMUNITIES_QUERY, repo_name=self._repo_name)
            record = await result.single()
            return record is not None and record["was_current"] is True

        return await self._session.execute_write(invalidate)

    async def set_communities_current(self, current: bool) -> None:
        """Record whether the stored communities describe the stored graph."""

        await self._write(SET_COMMUNITIES_CURRENT_QUERY, current=current)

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

    async def delete_stale_variables(
        self,
        paths: list[str],
        keep_entity_ids: list[str],
    ) -> None:
        """Remove variables in ``paths`` whose identity is not kept."""

        await self._write(
            DELETE_STALE_VARIABLES_QUERY,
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
        """Merge Function records under their defining files.

        A record without an ``embedding`` leaves its function without one.
        """

        await self._write(MERGE_FUNCTIONS_QUERY, batch)

    async def has_functions_without_embedding(self, outside_paths: list[str]) -> bool:
        """Tell whether a stored function outside these files has no embedding."""

        rows = await self._read(HAS_FUNCTIONS_WITHOUT_EMBEDDING_QUERY, paths=outside_paths)
        return any(row["found"] for row in rows)

    async def clear_embeddings(self) -> None:
        """Remove the paid provider's embedding of every function of the repository."""

        await _delete_in_batches(
            self._session, CLEAR_EMBEDDINGS_QUERY, repo_name=self._repo_name
        )

    async def fetch_locally_unembedded(self, version: str) -> list[str]:
        """Return the node IDs of functions without a local embedding of ``version``."""

        rows = await self._read(FETCH_LOCALLY_UNEMBEDDED_QUERY, version=version)
        return [row["node_id"] for row in rows]

    async def fetch_function_sources(self, node_ids: list[str]) -> list[dict[str, Any]]:
        """Return what an embedding can describe of these functions."""

        return await self._read(FETCH_FUNCTION_SOURCES_QUERY, node_ids=node_ids)

    async def store_local_embeddings(self, batch: list[dict[str, Any]], version: str) -> None:
        """Store the ``embedding`` that ``version`` gave each ``node_id``."""

        await self._write(STORE_LOCAL_EMBEDDINGS_QUERY, batch, version=version)

    async def activate_local_embeddings(self, version: str) -> None:
        """Let search use ``version`` if every function was embedded with it."""

        await self._write(ACTIVATE_LOCAL_EMBEDDINGS_QUERY, version=version)

    async def write_variables(self, batch: list[dict[str, Any]]) -> None:
        """Merge Variable records under their declaring files."""

        await self._write(MERGE_VARIABLES_QUERY, batch)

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
        # A delete can stop partway; the next push must then cluster again.
        await graph.set_communities_current(False)
        await graph.delete_repository()


async def delete_all_repository_graphs() -> None:
    """Delete repository-scoped nodes left behind by prior app sessions."""

    async with get_neo4j_driver().session() as session:
        await _delete_in_batches(session, DELETE_ALL_REPOSITORY_GRAPHS_QUERY)
