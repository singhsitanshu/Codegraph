"""Unit tests for repository-scoped Leiden community detection."""

import asyncio
import logging
from unittest.mock import AsyncMock, MagicMock, call, patch

import pytest

from app.communities.clustering import (
    COUNT_REPOSITORY_FUNCTIONS_QUERY,
    DROP_CODEBASE_GRAPH_QUERY,
    PROJECT_CODEBASE_GRAPH_QUERY,
    RUN_LEIDEN_QUERY,
    run_leiden_clustering,
)


def _mock_driver(results: list[MagicMock]) -> tuple[MagicMock, MagicMock]:
    session = MagicMock()
    session.run = AsyncMock(side_effect=results)
    session_context = MagicMock()
    session_context.__aenter__ = AsyncMock(return_value=session)
    session_context.__aexit__ = AsyncMock(return_value=None)
    driver = MagicMock()
    driver.session.return_value = session_context
    return driver, session


def _consumable_result() -> MagicMock:
    result = MagicMock()
    result.consume = AsyncMock()
    return result


def _data_result(records: list[dict]) -> MagicMock:
    result = MagicMock()
    result.data = AsyncMock(return_value=records)
    return result


def test_run_leiden_clustering_projects_writes_and_drops_graph() -> None:
    count_result = _data_result([{"node_count": 12}])
    projection = _consumable_result()
    leiden = MagicMock()
    leiden.data = AsyncMock(
        return_value=[{"communityCount": 3, "modularity": 0.42}]
    )
    dropped = _consumable_result()
    driver, session = _mock_driver([count_result, projection, leiden, dropped])

    with patch("app.communities.clustering.get_neo4j_driver", return_value=driver):
        result = asyncio.run(run_leiden_clustering("owner/repository"))

    assert result == {"communityCount": 3, "modularity": 0.42}
    graph_name = session.run.await_args_list[1].kwargs["graph_name"]
    assert graph_name.startswith("codebase_graph_owner/repository_")
    assert session.run.await_args_list == [
        call(
            COUNT_REPOSITORY_FUNCTIONS_QUERY,
            repo_name="owner/repository",
        ),
        call(
            PROJECT_CODEBASE_GRAPH_QUERY,
            graph_name=graph_name,
            repo_name="owner/repository",
        ),
        call(RUN_LEIDEN_QUERY, graph_name=graph_name),
        call(DROP_CODEBASE_GRAPH_QUERY, graph_name=graph_name),
    ]
    projection.consume.assert_awaited_once_with()
    dropped.consume.assert_awaited_once_with()


def test_projection_uses_modern_undirected_cypher_aggregation() -> None:
    assert "gds.graph.project.cypher" not in PROJECT_CODEBASE_GRAPH_QUERY
    assert "WITH gds.graph.project(" in PROJECT_CODEBASE_GRAPH_QUERY
    assert "OPTIONAL MATCH" in PROJECT_CODEBASE_GRAPH_QUERY
    assert "undirectedRelationshipTypes: ['*']" in PROJECT_CODEBASE_GRAPH_QUERY
    assert "gds.graph.drop($graph_name, false)" in DROP_CODEBASE_GRAPH_QUERY


def test_run_leiden_clustering_drops_graph_when_algorithm_fails() -> None:
    count_result = _data_result([{"node_count": 12}])
    projection = _consumable_result()
    leiden = MagicMock()
    leiden.data = AsyncMock(side_effect=RuntimeError("GDS failed"))
    dropped = _consumable_result()
    driver, session = _mock_driver([count_result, projection, leiden, dropped])

    with (
        patch("app.communities.clustering.get_neo4j_driver", return_value=driver),
        pytest.raises(RuntimeError, match="GDS failed"),
    ):
        asyncio.run(run_leiden_clustering("owner/repository"))

    assert session.run.await_count == 4
    dropped.consume.assert_awaited_once_with()


def test_run_leiden_clustering_drops_graph_when_projection_consume_fails() -> None:
    count_result = _data_result([{"node_count": 12}])
    projection = _consumable_result()
    projection.consume = AsyncMock(side_effect=RuntimeError("projection failed"))
    dropped = _consumable_result()
    driver, session = _mock_driver([count_result, projection, dropped])

    with (
        patch("app.communities.clustering.get_neo4j_driver", return_value=driver),
        pytest.raises(RuntimeError, match="projection failed"),
    ):
        asyncio.run(run_leiden_clustering("owner/repository"))

    graph_name = session.run.await_args_list[1].kwargs["graph_name"]
    assert session.run.await_args_list == [
        call(
            COUNT_REPOSITORY_FUNCTIONS_QUERY,
            repo_name="owner/repository",
        ),
        call(
            PROJECT_CODEBASE_GRAPH_QUERY,
            graph_name=graph_name,
            repo_name="owner/repository",
        ),
        call(
            DROP_CODEBASE_GRAPH_QUERY,
            graph_name=graph_name,
        ),
    ]
    dropped.consume.assert_awaited_once_with()


def test_repeatedly_cancelled_clustering_still_drops_its_projection() -> None:
    """A streaming server cancels the task again while it is cleaning up."""

    dropped = asyncio.Event()

    async def block_in_leiden() -> None:
        await asyncio.Event().wait()

    async def drop() -> None:
        await asyncio.sleep(0.01)
        dropped.set()

    leiden = MagicMock()
    leiden.data = AsyncMock(side_effect=block_in_leiden)
    drop_result = MagicMock()
    drop_result.consume = AsyncMock(side_effect=drop)
    driver, _ = _mock_driver(
        [
            _data_result([{"node_count": 12}]),
            _consumable_result(),
            leiden,
            drop_result,
        ]
    )

    async def scenario() -> None:
        clustering = asyncio.create_task(run_leiden_clustering("owner/repository"))
        await asyncio.sleep(0)
        for _ in range(2):
            clustering.cancel()
            await asyncio.sleep(0)
            await asyncio.sleep(0)
        with pytest.raises(asyncio.CancelledError):
            await clustering
        async with asyncio.timeout(1):
            await dropped.wait()

    with patch("app.communities.clustering.get_neo4j_driver", return_value=driver):
        asyncio.run(scenario())


def test_run_leiden_clustering_skips_empty_repository(caplog) -> None:
    count_result = _data_result([{"node_count": 0}])
    driver, session = _mock_driver([count_result])

    with patch("app.communities.clustering.get_neo4j_driver", return_value=driver):
        result = asyncio.run(run_leiden_clustering("owner/empty"))

    assert result == {"communityCount": 0, "modularity": 0.0}
    session.run.assert_awaited_once_with(
        COUNT_REPOSITORY_FUNCTIONS_QUERY,
        repo_name="owner/empty",
    )
    assert "Skipping clustering for owner/empty: 0 nodes found" in caplog.text


def test_run_leiden_clustering_warns_when_most_functions_are_singletons(
    caplog,
) -> None:
    caplog.set_level(logging.INFO, logger="app.communities.clustering")
    count_result = _data_result([{"node_count": 10}])
    projection = _consumable_result()
    leiden = _data_result(
        [
            {
                "communityCount": 9,
                "modularity": 0.1,
                "functionCount": 10,
                "singletonCount": 8,
                "projectedNodeCount": 10,
                "projectedRelationshipCount": 2,
            }
        ]
    )
    dropped = _consumable_result()
    driver, _ = _mock_driver([count_result, projection, leiden, dropped])

    with patch("app.communities.clustering.get_neo4j_driver", return_value=driver):
        asyncio.run(run_leiden_clustering("owner/sparse"))

    assert "projectedRelationships=2" in caplog.text
    assert "singletonRatio=0.800" in caplog.text
    assert "left 80% of functions in single-function communities" in caplog.text


def test_leiden_writes_final_communities_to_functions_only() -> None:
    assert "gds.leiden.mutate" in RUN_LEIDEN_QUERY
    assert "includeIntermediateCommunities" not in RUN_LEIDEN_QUERY
    assert "['Function']" in RUN_LEIDEN_QUERY
    assert "File-[:DEFINES]->" not in PROJECT_CODEBASE_GRAPH_QUERY
    assert "(s:File {repo_name: $repo_name})-[r:DEFINES]->" in PROJECT_CODEBASE_GRAPH_QUERY
    assert "t:ExternalFunction" in PROJECT_CODEBASE_GRAPH_QUERY
