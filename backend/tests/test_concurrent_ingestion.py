"""Overlapping writes to repository graphs; require the live Neo4j with GDS."""

import asyncio
from collections.abc import AsyncIterator, Coroutine, Iterator
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from neo4j import Driver

from app.communities.clustering import PROJECT_CODEBASE_GRAPH_QUERY, run_leiden_clustering
from app.database.driver import close_neo4j_driver
from app.graph.writer import delete_repository_graph
from app.ingestion.graph_ingestion import (
    apply_repository_changes,
    rebuild_repository_graph,
    rebuild_repository_graph_with_progress,
)
from app.ingestion.repository_ingestion import ingest_github_repository
from app.parsing.parse_results import IdentifiedFile
from app.parsing.parser import CodeParser
from app.parsing.source_identity import identify_parsed_source
from app.repositories.names import GitHubRepository


REPO = "test/concurrent-ingestion"
OTHER_REPO = "test/concurrent-ingestion-other"
CLEANUP_QUERY = "MATCH (n) WHERE n.repo_name IN $repo_names DETACH DELETE n"
TIMEOUT_SECONDS = 30


async def _fake_embeddings(texts: list[str]) -> list[list[float]]:
    return [[0.1, 0.2, 0.3] for _ in texts]


@pytest.fixture
def gds_database(live_neo4j: Driver) -> Iterator[Driver]:
    def clean() -> None:
        with live_neo4j.session() as session:
            session.run(CLEANUP_QUERY, repo_names=[REPO, OTHER_REPO]).consume()

    with live_neo4j.session() as session:
        try:
            session.run("RETURN gds.version() AS version").consume()
        except Exception:
            pytest.skip("Neo4j Graph Data Science is not installed")
    clean()
    with (
        patch(
            "app.ingestion.graph_ingestion.generate_embeddings",
            side_effect=_fake_embeddings,
        ),
        patch(
            "app.ingestion.graph_ingestion.label_and_store_communities",
            new=AsyncMock(),
        ),
    ):
        try:
            yield live_neo4j
        finally:
            clean()


def _run(scenario: Coroutine[Any, Any, None]) -> None:
    async def run() -> None:
        try:
            async with asyncio.timeout(TIMEOUT_SECONDS):
                await scenario
        finally:
            await close_neo4j_driver()

    asyncio.run(run())


async def _version(label: str, repo_name: str = REPO) -> list[IdentifiedFile]:
    """One repository version whose file and function names carry ``label``."""

    source = "\n".join(
        f"def {label}_{index}():\n    {label}_{(index + 1) % 40}()\n"
        for index in range(40)
    )
    file_path = f"src/{label}.py"
    parsed_source = await CodeParser().parse_file(file_path, source.encode("utf-8"))
    return [
        identify_parsed_source(
            parsed_source,
            repository=repo_name,
            file_path=file_path,
        )
    ]


def _stored_files(driver: Driver, repo_name: str = REPO) -> dict[str, int]:
    """Return each stored file path with its number of functions."""

    with driver.session() as session:
        return dict(
            session.run(
                "MATCH (file:File {repo_name: $repo_name}) "
                "OPTIONAL MATCH (file)-[:DEFINES]->(function:Function) "
                "RETURN file.path AS path, count(function) AS functions",
                repo_name=repo_name,
            ).values()
        )


def _projections(driver: Driver) -> list[str]:
    with driver.session() as session:
        return session.run(
            "CALL gds.graph.list() YIELD graphName "
            "WHERE graphName CONTAINS $repo_name RETURN graphName",
            repo_name=REPO,
        ).value()


def test_overlapping_rebuilds_leave_one_complete_version(
    gds_database: Driver,
) -> None:
    async def scenario() -> None:
        versions = [await _version(f"v{index}") for index in range(4)]
        await asyncio.gather(
            *(
                rebuild_repository_graph(
                    version, REPO, total_repo_tokens=1
                )
                for version in versions
            )
        )

    _run(scenario())

    stored = _stored_files(gds_database)
    assert len(stored) == 1
    assert list(stored.values()) == [40]


def test_overlapping_change_sets_are_all_applied(gds_database: Driver) -> None:
    async def scenario() -> None:
        changes = [await _version(f"v{index}") for index in range(4)]
        await asyncio.gather(
            *(apply_repository_changes(change, REPO, deleted_file_paths=[]) for change in changes)
        )

    _run(scenario())

    assert _stored_files(gds_database) == {f"src/v{index}.py": 40 for index in range(4)}


def test_simultaneous_clusterings_use_separate_projections(
    gds_database: Driver,
) -> None:
    """Another process does not share the in-process lock, only the database."""

    async def scenario() -> None:
        await rebuild_repository_graph(
            await _version("v"), REPO, total_repo_tokens=1
        )
        await asyncio.gather(*(run_leiden_clustering(REPO) for _ in range(4)))

    _run(scenario())

    assert _projections(gds_database) == []


def test_deletion_waits_for_a_running_rebuild(gds_database: Driver) -> None:
    async def scenario() -> None:
        updates = rebuild_repository_graph_with_progress(
            await _version("v"), REPO, total_repo_tokens=1
        )
        await anext(updates)
        deletion = asyncio.create_task(delete_repository_graph(REPO))
        await asyncio.sleep(0.5)
        assert not deletion.done()
        async for _ in updates:
            pass
        await deletion

    _run(scenario())

    assert _stored_files(gds_database) == {}


def test_different_repositories_are_rebuilt_in_parallel(
    gds_database: Driver,
    paid_api: None,
) -> None:
    async def scenario() -> None:
        files = await _version("v")
        other_files = await _version("v", OTHER_REPO)
        both_embedding = asyncio.Barrier(2)

        async def embed(texts: list[str]) -> list[list[float]]:
            await both_embedding.wait()
            return await _fake_embeddings(texts)

        with patch(
            "app.ingestion.graph_ingestion.generate_embeddings", side_effect=embed
        ):
            await asyncio.gather(
                rebuild_repository_graph(files, REPO, total_repo_tokens=1),
                rebuild_repository_graph(other_files, OTHER_REPO, total_repo_tokens=1),
            )

    _run(scenario())

    assert _stored_files(gds_database, REPO) == {"src/v.py": 40}
    assert _stored_files(gds_database, OTHER_REPO) == {"src/v.py": 40}


def test_cancelled_rebuild_releases_the_repository(
    gds_database: Driver, paid_api: None
) -> None:
    async def scenario() -> None:
        embedding_started = asyncio.Event()

        async def embed_forever(_texts: list[str]) -> list[list[float]]:
            embedding_started.set()
            await asyncio.Event().wait()
            raise AssertionError("unreachable")

        files = await _version("v")
        with patch(
            "app.ingestion.graph_ingestion.generate_embeddings",
            side_effect=embed_forever,
        ):
            rebuild = asyncio.create_task(
                rebuild_repository_graph(
                    files, REPO, total_repo_tokens=1
                )
            )
            await embedding_started.wait()
            rebuild.cancel()
            with suppress(asyncio.CancelledError):
                await rebuild
        await rebuild_repository_graph(
            files, REPO, total_repo_tokens=1
        )

    _run(scenario())

    assert _stored_files(gds_database) == {"src/v.py": 40}


def test_disconnected_stream_releases_the_repository(
    gds_database: Driver,
    tmp_path: Path,
) -> None:
    """Closing the event stream closes the graph write it is suspended in."""

    (tmp_path / "app.py").write_text("def app():\n    pass\n", encoding="utf-8")

    @asynccontextmanager
    async def download(_owner: str, _name: str) -> AsyncIterator[Path]:
        yield tmp_path

    async def scenario() -> None:
        events = ingest_github_repository(
            GitHubRepository(owner="test", name="concurrent-ingestion")
        )
        async for event in events:
            if getattr(event, "status", "").startswith("Pass 1"):
                break
        deletion = asyncio.create_task(delete_repository_graph(REPO))
        await asyncio.sleep(0.5)
        assert not deletion.done()
        await events.aclose()
        await deletion

    with patch(
        "app.ingestion.repository_ingestion.download_and_extract_repo", new=download
    ):
        _run(scenario())

    assert _stored_files(gds_database) == {}


def test_unresolved_calls_to_a_common_name_do_not_join_functions(gds_database: Driver) -> None:
    """``get`` is defined here, so calls to an unknown ``get`` share nothing."""

    async def scenario() -> None:
        parser = CodeParser()
        sources = {
            "store.py": "def get(): pass\n",
            "one.py": "def one(x):\n    x.get()\n    x.shared()\ndef alone(x):\n    x.get()\n",
            "two.py": "def two(x):\n    x.get()\n    x.shared()\n",
        }
        files = [
            identify_parsed_source(
                await parser.parse_file(path, source.encode()), repository=REPO, file_path=path
            )
            for path, source in sources.items()
        ]
        with patch("app.ingestion.graph_ingestion.run_leiden_clustering", new=AsyncMock()):
            await rebuild_repository_graph(files, REPO, total_repo_tokens=1)

    _run(scenario())

    with gds_database.session() as session:
        projected = session.run(
            PROJECT_CODEBASE_GRAPH_QUERY, repo_name=REPO, graph_name=f"{REPO}-projection"
        ).single()
        session.run("CALL gds.graph.drop($name)", name=f"{REPO}-projection").consume()
        plan = session.run(
            "EXPLAIN " + PROJECT_CODEBASE_GRAPH_QUERY, repo_name=REPO, graph_name="unused"
        ).consume().plan

    assert projected is not None
    # Three files, four functions and ``shared``; four DEFINES and two CALLS, both ways.
    assert projected["nodeCount"] == 8
    assert projected["relationshipCount"] == 12
    assert "AllNodesScan" not in str(plan)
