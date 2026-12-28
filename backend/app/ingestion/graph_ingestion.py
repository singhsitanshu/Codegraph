"""Turn identified source files into a repository's stored code graph.

One ingestion extracts File, Function and Variable records, resolves calls, writes
the records in bounded transactions, then clusters the graph and labels its
communities. With paid APIs enabled it also embeds every function while storing it;
otherwise a local model embeds the stored functions, if one is available. Search
uses embeddings only while every function of the repository has one.
Progress is reported on the shared ingestion scale.
A rebuild and an incremental update of one repository never overlap in a process.
"""

import asyncio
import logging
from collections import deque
from collections.abc import AsyncGenerator, Mapping
from contextlib import aclosing
from dataclasses import dataclass
from time import perf_counter
from typing import Any

from app.communities.clustering import run_leiden_clustering
from app.communities.summarizer import label_and_store_communities
from app.config import settings
from app.embeddings import local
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
from app.ingestion.stored_symbols import StoredSymbols
from app.parsing.entity_identity import normalize_repository_path
from app.parsing.parse_results import CallSite, IdentifiedFile
from app.parsing.symbols.records import STORED_FORMAT, FileSymbols, decode_symbols, encode_symbols
from app.tokens import DEFAULT_TOKEN_MODEL


logger = logging.getLogger(__name__)

LOCAL_EMBEDDING_BATCH_SIZE = 32
"""Functions embedded per request, which is also how often progress is reported."""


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


async def _plain_function_batches(
    functions: list[dict[str, Any]],
) -> AsyncGenerator[list[dict[str, Any]]]:
    """Yield the functions as they are, for a graph without embeddings."""

    if functions:
        yield functions


@dataclass(frozen=True, slots=True)
class _GraphRecords:
    """Everything one ingestion writes, with calls resolved to their targets."""

    files: list[dict[str, Any]]
    functions: list[dict[str, Any]]
    variables: list[dict[str, Any]]
    calls: list[dict[str, Any]]
    external_calls: list[dict[str, Any]]


async def _resolve_changes(
    graph: RepositoryGraphWriter,
    repo_name: str,
    files: list[dict[str, Any]],
    functions: list[dict[str, Any]],
    function_calls: dict[str, list[CallSite]],
    variables: list[dict[str, Any]],
    affected_paths: list[str],
) -> _GraphRecords:
    """Resolve changed files, reading only the stored files their calls lead to.

    Files without readable symbols are left out: calls into them stay unresolved
    until the repository is ingested again.
    """

    stored = await graph.fetch_file_paths_outside(affected_paths, STORED_FORMAT)
    readable_paths = {file["path"] for file in stored if file["readable"]}
    # Older records need one validation before their paths can guide imports.
    # Even an unreadable file that is never imported can affect path ambiguity.
    loaded = {
        file["path"]: decode_symbols(file["unchecked_symbols"])
        for file in stored
        if file["unchecked_symbols"] is not None
    }
    readable_paths.update(path for path, file in loaded.items() if file is not None)
    for batch in chunk_data(
        [
            {"path": path, "format": STORED_FORMAT if file is not None else -STORED_FORMAT}
            for path, file in loaded.items()
        ],
        DEFAULT_BATCH_SIZE,
    ):
        await graph.store_symbol_checks(batch)

    unreadable = len(stored) - len(readable_paths)
    symbols = StoredSymbols(
        {file["path"]: file["symbols"] for file in files},
        readable_paths,
    )
    definitions = list(functions)
    while True:
        if symbols.missing:
            paths = sorted(symbols.missing)
            unread = sorted(symbols.missing - loaded.keys())
            if unread:
                loaded.update(
                    (file["path"], decode_symbols(file["symbols"]))
                    for file in await graph.fetch_file_symbols(unread)
                )
            for path in paths:
                file = loaded.pop(path, None)
                symbols.load(path, file)
                unreadable += file is None
            definitions += await graph.fetch_definitions(paths)
        records = _resolve_records(
            repo_name, files, functions, function_calls, variables, definitions, symbols
        )
        if not symbols.missing:
            break
    if unreadable:
        logger.warning(
            "%d stored files of %s have no readable symbols; "
            "ingest the repository again to link calls to them",
            unreadable, repo_name,
        )
    return records


async def _is_clustered_structure_unchanged(
    graph: RepositoryGraphWriter, records: _GraphRecords, affected_paths: list[str]
) -> bool:
    """Tell whether community detection and labeling would get the input they had."""

    stored = {
        record["entity_id"]: (
            record["qualified_name"],
            {(is_function, key) for is_function, key in record["targets"]},
        )
        for record in await graph.fetch_clustered_structure(affected_paths)
    }
    resolved: dict[str, tuple[str, set[tuple[bool, str]]]] = {
        function["entity_id"]: (function["qualified_name"], set())
        for function in records.functions
    }
    for call in records.calls:
        resolved[call["caller_id"]][1].add((True, call["target_id"]))
    for call in records.external_calls:
        resolved[call["caller_id"]][1].add((False, call["target_name"]))
    return stored == resolved


def _resolve_records(
    repo_name: str,
    files: list[dict[str, Any]],
    functions: list[dict[str, Any]],
    function_calls: dict[str, list[CallSite]],
    variables: list[dict[str, Any]],
    definitions: list[dict[str, Any]],
    symbols: Mapping[str, FileSymbols],
) -> _GraphRecords:
    """Resolve calls against ``definitions`` and ``symbols`` of the repository."""

    stage_started = perf_counter()
    calls, external_calls, ambiguous_calls = resolve_calls(
        functions,
        function_calls,
        definitions,
        symbols,
        repo_name,
    )
    logger.info(
        "Ingestion %s: resolved %d functions and %d call edges in %.2fs",
        repo_name, len(functions), len(calls) + len(external_calls),
        perf_counter() - stage_started,
    )
    return _GraphRecords(
        files=[
            {
                **file,
                "symbols": encode_symbols(file["symbols"]),
                "symbols_checked_format": STORED_FORMAT,
            }
            for file in files
        ],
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


def _build_records(repo_name: str, files: list[IdentifiedFile]) -> _GraphRecords:
    """Extract and resolve the records for a complete repository."""

    file_records, functions, function_calls = extract_graph_records(files, repo_name)
    return _resolve_records(
        repo_name,
        file_records,
        functions,
        function_calls,
        extract_variable_records(files),
        functions,
        {file["path"]: file["symbols"] for file in file_records},
    )


async def _write_records(
    graph: RepositoryGraphWriter,
    repo_name: str,
    records: _GraphRecords,
    batch_size: int,
    *,
    embed: bool,
) -> AsyncGenerator[IngestionProgress]:
    """Store records through bounded file, definition, and call passes."""

    yield IngestionProgress(
        "Pass 1: Creating Files...",
        ingestion_progress.FILES_STARTED,
    )
    for batch in chunk_data(records.files, batch_size):
        await graph.write_files(batch)

    function_pass = f"Pass 2: {'Embedding and ' if embed else ''}Creating Functions"
    yield IngestionProgress(
        f"{function_pass}...",
        ingestion_progress.FUNCTIONS.start,
    )
    stage_started = perf_counter()
    function_count = 0
    total_functions = len(records.functions)
    batches = _embedded_function_batches if embed else _plain_function_batches
    async with aclosing(batches(records.functions)) as function_groups:
        async for function_group in function_groups:
            for function_batch in chunk_data(function_group, batch_size):
                await graph.write_functions(function_batch)
                function_count += len(function_batch)
                yield IngestionProgress(
                    f"{function_pass} ({function_count}/{total_functions})...",
                    ingestion_progress.FUNCTIONS.at(function_count, total_functions),
                )
    logger.info(
        "Ingestion %s: %sstored functions in %.2fs",
        repo_name, "embedded and " if embed else "", perf_counter() - stage_started,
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


async def _embed_locally(
    graph: RepositoryGraphWriter, repo_name: str
) -> AsyncGenerator[IngestionProgress]:
    """Embed the stored functions that the current local model has not embedded yet.

    Search by words works without this, so a missing or failing model ends the
    stage instead of the ingestion. What was embedded so far is kept for the next
    ingestion, but is not searched.
    """

    if not settings.use_local_embeddings:
        return
    stage_started = perf_counter()
    embedder = await local.get_local_embedder()
    if embedder is None:
        logger.info("Ingestion %s: no local embedding model is available", repo_name)
        yield IngestionProgress(
            "Local embeddings are unavailable; search will match words only.",
            ingestion_progress.LOCAL_EMBEDDING.start,
        )
        return

    node_ids = await graph.fetch_locally_unembedded(embedder.version)
    total, completed = len(node_ids), 0
    yield IngestionProgress(
        f"Embedding functions locally (0/{total})...",
        ingestion_progress.LOCAL_EMBEDDING.start,
    )
    for batch in chunk_data(node_ids, LOCAL_EMBEDDING_BATCH_SIZE):
        functions = await graph.fetch_function_sources(batch)
        try:
            vectors = await embedder.documents(
                [local.document_text(function) for function in functions]
            )
        except local.LocalEmbeddingError as exc:
            logger.warning(
                "Ingestion %s: local embedding stopped after %d of %d functions: %s",
                repo_name, completed, total, exc,
            )
            yield IngestionProgress(
                f"Local embedding stopped ({completed}/{total}); search will match words only.",
                ingestion_progress.LOCAL_EMBEDDING.at(completed, total),
            )
            return
        await graph.store_local_embeddings(
            [
                {"node_id": function["node_id"], "embedding": vector}
                for function, vector in zip(functions, vectors, strict=True)
            ],
            embedder.version,
        )
        completed += len(batch)
        yield IngestionProgress(
            f"Embedding functions locally ({completed}/{total})...",
            ingestion_progress.LOCAL_EMBEDDING.at(completed, total),
        )
    await graph.activate_local_embeddings(embedder.version)
    logger.info(
        "Ingestion %s: embedded %d functions locally in %.2fs",
        repo_name, total, perf_counter() - stage_started,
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
    async with open_repository_graph_writer(repo_name) as graph:
        await graph.set_communities_current(True)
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

    records = await asyncio.to_thread(_build_records, repo_name, files)
    async with repository_write_lock(repo_name):
        async with open_repository_graph_writer(repo_name) as graph:
            await graph.set_communities_current(False)
            await graph.delete_repository()
            await graph.store_token_baseline(total_repo_tokens, DEFAULT_TOKEN_MODEL)
            async with aclosing(
                _write_records(
                    graph, repo_name, records, batch_size, embed=settings.ENABLE_PAID_API
                )
            ) as updates:
                async for update in updates:
                    yield update
            async with aclosing(_embed_locally(graph, repo_name)) as updates:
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


async def _prepare_embeddings(
    graph: RepositoryGraphWriter, repo_name: str, affected_paths: list[str]
) -> bool:
    """Decide whether an update embeds its functions, dropping outdated embeddings.

    Search by meaning would silently miss the functions that have no embedding,
    so an update never leaves a repository with only some of them.
    """

    if settings.ENABLE_PAID_API:
        if not await graph.has_functions_without_embedding(affected_paths):
            return True
        logger.warning(
            "%s was stored without embeddings; ingest it again to search it by meaning",
            repo_name,
        )
    await graph.clear_embeddings()
    return False


async def apply_repository_changes(
    changed_files: list[IdentifiedFile],
    repo_name: str,
    deleted_file_paths: list[str],
) -> None:
    """Update one repository's graph from added, edited and deleted files.

    Definitions that disappeared from those files are removed, surviving IDs
    keep their incoming edges, and outgoing calls from the changed files are
    rebuilt. Current communities are kept when the functions, their qualified
    names and their call targets are unchanged.
    The stored token baseline still describes the last full rebuild.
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
            # Even a skipped update rewrites calls across multiple transactions.
            was_current = await graph.invalidate_communities()
            embed = await _prepare_embeddings(graph, repo_name, affected_paths)
            records = await _resolve_changes(
                graph, repo_name, files, functions, function_calls, variables, affected_paths
            )
            unchanged = was_current and await _is_clustered_structure_unchanged(
                graph, records, affected_paths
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
                _write_records(graph, repo_name, records, DEFAULT_BATCH_SIZE, embed=embed)
            )
            await graph.delete_orphan_external_functions()
            if unchanged:
                await graph.set_communities_current(True)
                logger.info("Ingestion %s: communities are unaffected", repo_name)
            await _discard_progress(_embed_locally(graph, repo_name))
        if not unchanged:
            await _discard_progress(_update_communities(repo_name))
