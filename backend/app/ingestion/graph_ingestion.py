"""Turn identified source files into a repository's stored code graph.

One ingestion extracts File, Function and Variable records, resolves calls, embeds every
function, writes the records in bounded transactions, then clusters the graph
and labels its communities. Progress is reported on the shared ingestion scale.
A rebuild and an incremental update of one repository never overlap in a process.
"""

import asyncio
import logging
from collections import deque
from collections.abc import AsyncGenerator
from contextlib import aclosing
from dataclasses import dataclass
from time import perf_counter
from typing import Any

from app.communities.clustering import run_leiden_clustering
from app.communities.summarizer import label_and_store_communities
from app.embeddings.generation import (
    EMBEDDING_REQUEST_BATCH_SIZE,
    MAX_CONCURRENT_EMBEDDING_REQUESTS,
    generate_embeddings,
)
from app.graph.repository_lock import repository_write_lock
from app.graph.writer import (
    DEFAULT_BATCH_SIZE,
    RepositoryGraphWriter,
    open_repository_graph_writer,
)
from app.ingestion import ingestion_progress
from app.ingestion.batching import chunk_data
from app.ingestion.graph_records import (
    extract_graph_records,
    extract_variable_records,
    resolve_calls,
)
from app.parsing.entity_identity import normalize_repository_path
from app.parsing.parse_results import CallSite, IdentifiedFile
from app.parsing.symbols.records import decode_symbols, encode_symbols
from app.tokens import DEFAULT_TOKEN_MODEL


logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class IngestionProgress:
    """One update on the ingestion stream's progress scale."""

    status: str
    progress: int


def _function_embedding_text(function: dict[str, Any]) -> str:
    """Build stable semantic context from currently available AST fields."""

    return (
        f"Function: {function['qualified_name']}\n"
        f"File: {function['file_path']}"
    )


async def _embedded_function_batches(
    functions: list[dict[str, Any]],
) -> AsyncGenerator[list[dict[str, Any]]]:
    """Embed each distinct input once, with bounded request prefetch."""

    groups: dict[str, list[dict[str, Any]]] = {}
    for function in functions:
        groups.setdefault(_function_embedding_text(function), []).append(function)
    inputs = iter(chunk_data(list(groups), EMBEDDING_REQUEST_BATCH_SIZE))
    pending: deque[tuple[list[str], asyncio.Task]] = deque()
    try:
        for _ in range(MAX_CONCURRENT_EMBEDDING_REQUESTS):
            batch = next(inputs, None)
            if batch is not None:
                pending.append((batch, asyncio.create_task(generate_embeddings(batch))))
        while pending:
            batch, task = pending.popleft()
            vectors = await task
            yield [
                {**function, "embedding": vector}
                for text, vector in zip(batch, vectors, strict=True)
                for function in groups[text]
            ]
            following = next(inputs, None)
            if following is not None:
                pending.append((following, asyncio.create_task(generate_embeddings(following))))
    finally:
        for _, task in pending:
            if not task.done():
                task.cancel()
        await asyncio.gather(*(task for _, task in pending), return_exceptions=True)


@dataclass(frozen=True, slots=True)
class _GraphRecords:
    """Everything one ingestion writes, with calls resolved to their targets."""

    files: list[dict[str, Any]]
    functions: list[dict[str, Any]]
    variables: list[dict[str, Any]]
    calls: list[dict[str, Any]]
    external_calls: list[dict[str, Any]]


def _decode_stored_files(
    repo_name: str, stored_files: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Read stored symbols, leaving out files whose symbols cannot be read.

    Calls into such a file stay unresolved until the repository is ingested
    again, because nothing tells which of its functions a caller can reach.
    """

    files = [
        {"path": file["path"], "symbols": symbols}
        for file in stored_files
        if (symbols := decode_symbols(file["symbols"])) is not None
    ]
    if len(files) != len(stored_files):
        logger.warning(
            "%d of %d stored files of %s have no readable symbols; "
            "ingest the repository again to link calls to them",
            len(stored_files) - len(files), len(stored_files), repo_name,
        )
    return files


def _resolve_records(
    repo_name: str,
    files: list[dict[str, Any]],
    functions: list[dict[str, Any]],
    function_calls: dict[str, list[CallSite]],
    variables: list[dict[str, Any]],
    existing_definitions: list[dict[str, Any]],
    existing_files: list[dict[str, Any]],
) -> _GraphRecords:
    """Resolve calls against the written and the already stored definitions."""

    stage_started = perf_counter()
    calls, external_calls, ambiguous_calls = resolve_calls(
        functions,
        function_calls,
        [*existing_definitions, *functions],
        [*existing_files, *files],
        repo_name,
    )
    logger.info(
        "Ingestion %s: resolved %d functions and %d call edges in %.2fs",
        repo_name, len(functions), len(calls) + len(external_calls),
        perf_counter() - stage_started,
    )
    return _GraphRecords(
        files=[{**file, "symbols": encode_symbols(file["symbols"])} for file in files],
        functions=[
            {
                **function,
                "ambiguous_calls": ambiguous_calls.get(function["entity_id"], []),
            }
            for function in functions
        ],
        variables=variables,
        calls=calls,
        external_calls=external_calls,
    )


async def _write_records(
    graph: RepositoryGraphWriter,
    repo_name: str,
    records: _GraphRecords,
    batch_size: int,
) -> AsyncGenerator[IngestionProgress]:
    """Store records through bounded file, definition, and call passes."""

    yield IngestionProgress(
        "Pass 1: Creating Files...",
        ingestion_progress.FILES_STARTED,
    )
    for batch in chunk_data(records.files, batch_size):
        await graph.write_files(batch)

    yield IngestionProgress(
        "Pass 2: Embedding and Creating Functions...",
        ingestion_progress.FUNCTIONS.start,
    )
    stage_started = perf_counter()
    function_count = 0
    total_functions = len(records.functions)
    async with aclosing(
        _embedded_function_batches(records.functions)
    ) as embedded_batches:
        async for embedded_group in embedded_batches:
            for embedded_batch in chunk_data(embedded_group, batch_size):
                await graph.write_functions(embedded_batch)
                function_count += len(embedded_batch)
                yield IngestionProgress(
                    f"Pass 2: Embedding and Creating Functions ({function_count}/{total_functions})...",
                    ingestion_progress.FUNCTIONS.at(function_count, total_functions),
                )
    logger.info(
        "Ingestion %s: embedded and stored functions in %.2fs",
        repo_name, perf_counter() - stage_started,
    )

    stage_started = perf_counter()
    for batch in chunk_data(records.variables, batch_size):
        await graph.write_variables(batch)
    logger.info(
        "Ingestion %s: stored %d constants and class attributes in %.2fs",
        repo_name, len(records.variables), perf_counter() - stage_started,
    )

    yield IngestionProgress(
        "Pass 3: Mapping Dependencies...",
        ingestion_progress.DEPENDENCIES.start,
    )
    stage_started = perf_counter()
    call_count = 0
    total_calls = len(records.calls) + len(records.external_calls)
    for write_calls, calls in (
        (graph.write_calls, records.calls),
        (graph.write_external_calls, records.external_calls),
    ):
        for batch in chunk_data(calls, batch_size):
            await write_calls(batch)
            call_count += len(batch)
            yield IngestionProgress(
                f"Pass 3: Mapping Dependencies ({call_count}/{total_calls})...",
                ingestion_progress.DEPENDENCIES.at(call_count, total_calls),
            )
    logger.info(
        "Ingestion %s: stored dependencies in %.2fs",
        repo_name, perf_counter() - stage_started,
    )


async def _update_communities(repo_name: str) -> AsyncGenerator[IngestionProgress]:
    """Cluster the stored graph and label the detected communities."""

    yield IngestionProgress(
        "Detecting architectural communities...",
        ingestion_progress.COMMUNITY_DETECTION_STARTED,
    )
    stage_started = perf_counter()
    await run_leiden_clustering(repo_name)
    logger.info(
        "Ingestion %s: clustered graph in %.2fs",
        repo_name, perf_counter() - stage_started,
    )
    yield IngestionProgress(
        "Labeling architectural communities...",
        ingestion_progress.COMMUNITY_LABELING_STARTED,
    )
    stage_started = perf_counter()
    await label_and_store_communities(repo_name)
    logger.info(
        "Ingestion %s: labeled communities in %.2fs",
        repo_name, perf_counter() - stage_started,
    )
    yield IngestionProgress(
        "Completing transaction...",
        ingestion_progress.COMMITTING,
    )


async def _discard_progress(updates: AsyncGenerator[IngestionProgress]) -> None:
    """Run a progress-reporting stage for a caller that does not report it."""

    async with aclosing(updates):
        async for _ in updates:
            pass


async def rebuild_repository_graph_with_progress(
    files: list[IdentifiedFile],
    repo_name: str,
    total_repo_tokens: int,
    batch_size: int = DEFAULT_BATCH_SIZE,
) -> AsyncGenerator[IngestionProgress]:
    """Replace one repository's graph with ``files``, its complete source.

    ``total_repo_tokens`` is stored as the repository's token baseline. The
    repository stays locked until the generator finishes or is closed, so a
    caller that may stop early must close it, for example with ``aclosing``.
    """

    if batch_size <= 0:
        raise ValueError("batch_size must be greater than zero")

    records = _resolve_records(
        repo_name,
        *extract_graph_records(files, repo_name),
        variables=extract_variable_records(files),
        existing_definitions=[],
        existing_files=[],
    )
    async with repository_write_lock(repo_name):
        async with open_repository_graph_writer(repo_name) as graph:
            await graph.delete_repository()
            await graph.store_token_baseline(total_repo_tokens, DEFAULT_TOKEN_MODEL)
            async with aclosing(
                _write_records(graph, repo_name, records, batch_size)
            ) as updates:
                async for update in updates:
                    yield update
        async with aclosing(_update_communities(repo_name)) as updates:
            async for update in updates:
                yield update


async def rebuild_repository_graph(
    files: list[IdentifiedFile],
    repo_name: str,
    total_repo_tokens: int,
) -> None:
    """Replace one repository's graph without reporting progress."""

    await _discard_progress(
        rebuild_repository_graph_with_progress(files, repo_name, total_repo_tokens)
    )


async def apply_repository_changes(
    changed_files: list[IdentifiedFile],
    repo_name: str,
    deleted_file_paths: list[str],
) -> None:
    """Update one repository's graph from added, edited and deleted files.

    Definitions that disappeared from those files are removed, surviving IDs
    keep their incoming edges, and outgoing calls from the changed files are
    rebuilt. The stored token baseline still describes the last full rebuild.
    """

    files, functions, function_calls = extract_graph_records(changed_files, repo_name)
    variables = extract_variable_records(changed_files)
    changed_paths = [file["path"] for file in files]
    deleted_paths = sorted(
        {normalize_repository_path(path) for path in deleted_file_paths}
        - set(changed_paths)
    )
    affected_paths = sorted({*changed_paths, *deleted_paths})

    async with repository_write_lock(repo_name):
        async with open_repository_graph_writer(repo_name) as graph:
            records = _resolve_records(
                repo_name,
                files,
                functions,
                function_calls,
                variables,
                existing_definitions=await graph.fetch_definitions_outside(
                    affected_paths
                ),
                existing_files=_decode_stored_files(
                    repo_name, await graph.fetch_file_symbols_outside(affected_paths)
                ),
            )
            if deleted_paths:
                await graph.delete_files(deleted_paths)
            await graph.delete_stale_functions(
                affected_paths,
                [function["entity_id"] for function in functions],
            )
            await graph.delete_stale_variables(
                affected_paths,
                [variable["entity_id"] for variable in variables],
            )
            await graph.delete_outgoing_calls(changed_paths)
            await _discard_progress(
                _write_records(graph, repo_name, records, DEFAULT_BATCH_SIZE)
            )
            await graph.delete_orphan_external_functions()
        await _discard_progress(_update_communities(repo_name))
