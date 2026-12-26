"""Tests for repository-scoped graph deletion."""

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from neo4j import Driver
from neo4j.exceptions import ClientError, ServiceUnavailable, TransientError

from app.database.driver import close_neo4j_driver
from app.graph.writer import (
    DELETE_ALL_REPOSITORY_GRAPHS_QUERY,
    DELETE_REPOSITORY_QUERY,
    delete_all_repository_graphs,
    delete_repository_graph,
)
from app.main import app, lifespan


@pytest.fixture
def delete_session():
    session = MagicMock()
    session.run = AsyncMock()
    session.run.return_value.consume = AsyncMock()
    session.execute_write = AsyncMock()
    session_context = MagicMock()
    session_context.__aenter__ = AsyncMock(return_value=session)
    session_context.__aexit__ = AsyncMock(return_value=None)
    driver = MagicMock()
    driver.session.return_value = session_context

    with patch("app.graph.writer.get_neo4j_driver", return_value=driver):
        yield session


def test_delete_repository_graph_uses_scoped_detach_delete(delete_session) -> None:
    asyncio.run(delete_repository_graph("owner/repository"))

    assert "node.repo_name = $repo_name" in DELETE_REPOSITORY_QUERY
    assert "DETACH DELETE node } IN TRANSACTIONS OF 1000 ROWS" in DELETE_REPOSITORY_QUERY
    delete_session.run.assert_awaited_once_with(
        DELETE_REPOSITORY_QUERY,
        repo_name="owner/repository",
    )
    delete_session.run.return_value.consume.assert_awaited_once_with()
    # The community flag is cleared first, in case the delete stops partway.
    delete_session.execute_write.assert_awaited_once()
    names = [call[0] for call in delete_session.mock_calls]
    assert names.index("execute_write") < names.index("run")


def test_delete_all_repository_graphs_removes_only_scoped_nodes(delete_session) -> None:
    asyncio.run(delete_all_repository_graphs())

    assert "node.repo_name IS NOT NULL" in DELETE_ALL_REPOSITORY_GRAPHS_QUERY
    assert (
        "DETACH DELETE node } IN TRANSACTIONS OF 1000 ROWS"
        in DELETE_ALL_REPOSITORY_GRAPHS_QUERY
    )
    delete_session.run.assert_awaited_once_with(DELETE_ALL_REPOSITORY_GRAPHS_QUERY)
    delete_session.run.return_value.consume.assert_awaited_once_with()
    delete_session.execute_write.assert_not_awaited()


def test_delete_repository_retries_a_transient_consume_error(delete_session) -> None:
    consume = delete_session.run.return_value.consume
    consume.side_effect = [TransientError("temporary failure"), None]

    with patch("app.graph.writer.asyncio.sleep", new_callable=AsyncMock) as sleep:
        asyncio.run(delete_repository_graph("owner/repository"))

    assert delete_session.run.await_count == consume.await_count == 2
    sleep.assert_awaited_once_with(0.1)


def test_delete_repository_propagates_a_non_retryable_error(delete_session) -> None:
    error = ClientError("invalid query")
    delete_session.run.side_effect = error

    with (
        patch("app.graph.writer.asyncio.sleep", new_callable=AsyncMock) as sleep,
        pytest.raises(ClientError) as caught,
    ):
        asyncio.run(delete_repository_graph("owner/repository"))

    assert caught.value is error
    delete_session.run.assert_awaited_once()
    sleep.assert_not_awaited()


def test_startup_delete_bounds_retries(delete_session) -> None:
    error = ServiceUnavailable("connection lost")
    delete_session.run.side_effect = error
    elapsed = 0.0

    async def advance_time(delay: float) -> None:
        nonlocal elapsed
        elapsed += delay

    with (
        patch("app.graph.writer.monotonic", side_effect=lambda: elapsed),
        patch("app.graph.writer.asyncio.sleep", side_effect=advance_time) as sleep,
        pytest.raises(ServiceUnavailable) as caught,
    ):
        asyncio.run(delete_all_repository_graphs())

    assert caught.value is error
    assert elapsed == 30.0
    assert delete_session.run.await_count == sleep.await_count + 1
    assert 1 < sleep.await_count <= 12
    assert max(call.args[0] for call in sleep.await_args_list) == 5.0


@pytest.mark.parametrize("label", ["File", "Variable"])
def test_delete_repository_across_batches_preserves_other_nodes(
    live_neo4j: Driver, label: str
) -> None:
    marker = uuid4().hex
    target_repo = f"integration/delete-{marker}"
    other_repo = f"integration/keep-{marker}"

    async def delete() -> None:
        try:
            await delete_repository_graph(target_repo)
        finally:
            await close_neo4j_driver()

    with live_neo4j.session() as session:
        try:
            session.run(
                "CREATE (repo:Repository {repo_name: $target_repo, test_marker: $marker}) "
                "CREATE (:Repository {repo_name: $other_repo, test_marker: $marker}) "
                "CREATE (:DeleteTestUnrelated {test_marker: $marker}) "
                "WITH repo UNWIND range(1, 1001) AS i "
                f"CREATE (repo)-[:CONTAINS]->(:{label} {{repo_name: $target_repo, "
                "path: toString(i), test_marker: $marker})",
                target_repo=target_repo,
                other_repo=other_repo,
                marker=marker,
            ).consume()

            asyncio.run(delete())

            remaining = session.run(
                "MATCH (node {test_marker: $marker}) "
                "RETURN node.repo_name AS repo_name, count(*) AS node_count",
                marker=marker,
            )
            assert {row["repo_name"]: row["node_count"] for row in remaining} == {
                other_repo: 1,
                None: 1,
            }
        finally:
            session.run(
                "MATCH (node {test_marker: $marker}) DETACH DELETE node", marker=marker
            ).consume()


def test_lifespan_cleans_stale_graphs_on_startup() -> None:
    initialize = AsyncMock()
    cleanup = AsyncMock()
    close_driver = AsyncMock()

    async def run_lifespan() -> None:
        async with lifespan(app):
            cleanup.assert_awaited_once_with()

    with (
        patch("app.main.initialize_database", new=initialize),
        patch("app.main.delete_all_repository_graphs", new=cleanup),
        patch("app.main.close_neo4j_driver", new=close_driver),
    ):
        asyncio.run(run_lifespan())

    initialize.assert_awaited_once_with()
    close_driver.assert_awaited_once_with()


def test_lifespan_releases_the_driver_when_schema_setup_fails() -> None:
    close_driver = AsyncMock()

    async def run_lifespan() -> None:
        async with lifespan(app):
            pass

    with (
        patch(
            "app.main.initialize_database",
            new=AsyncMock(side_effect=RuntimeError("Neo4j unreachable")),
        ),
        patch("app.main.close_neo4j_driver", new=close_driver),
        pytest.raises(RuntimeError),
    ):
        asyncio.run(run_lifespan())

    close_driver.assert_awaited_once_with()


def test_delete_repository_endpoint_normalizes_and_deletes_scope() -> None:
    delete_graph = AsyncMock()
    with patch("app.graph.routes.delete_repository_graph", new=delete_graph):
        response = TestClient(app).delete(
            "/api/repositories/owner%2Frepository.git"
        )

    assert response.status_code == 200
    assert response.json() == {
        "status": "success",
        "repo_name": "owner/repository",
    }
    delete_graph.assert_awaited_once_with("owner/repository")


def test_delete_repository_endpoint_rejects_invalid_scope() -> None:
    delete_graph = AsyncMock()
    with patch("app.graph.routes.delete_repository_graph", new=delete_graph):
        response = TestClient(app).delete(
            "/api/repositories/owner/repository/extra"
        )

    assert response.status_code == 422
    delete_graph.assert_not_awaited()


def test_browser_cleanup_endpoint_accepts_json_scope() -> None:
    delete_graph = AsyncMock()
    with patch("app.graph.routes.delete_repository_graph", new=delete_graph):
        response = TestClient(app).request(
            "DELETE",
            "/api/repo",
            json={"repo_name": " owner/repository.git "},
        )

    assert response.status_code == 200
    assert response.json() == {
        "status": "success",
        "repo_name": "owner/repository",
    }
    delete_graph.assert_awaited_once_with("owner/repository")


def test_browser_cleanup_endpoint_rejects_invalid_scope() -> None:
    delete_graph = AsyncMock()
    with patch("app.graph.routes.delete_repository_graph", new=delete_graph):
        response = TestClient(app).request(
            "DELETE",
            "/api/repo",
            json={"repo_name": "not-a-repository"},
        )

    assert response.status_code == 422
    delete_graph.assert_not_awaited()
