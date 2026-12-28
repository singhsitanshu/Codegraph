"""Tests for keeping repository graphs between runs of the desktop app."""

import asyncio
from collections.abc import AsyncIterator, Iterator
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from neo4j import Driver
from neo4j.exceptions import ServiceUnavailable

from app.database.driver import close_neo4j_driver
from app.graph.queries import fetch_repository_names
from app.main import app, lifespan


ENDPOINT = "/api/desktop/repositories"


@pytest.fixture
def desktop(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CODEGRAPH_DESKTOP", "1")


@pytest.fixture
def stored_names() -> Iterator[list[object]]:
    """Fake the names Neo4j returns; tests fill the yielded list."""

    names: list[object] = []

    async def records() -> AsyncIterator[dict[str, object]]:
        for name in names:
            yield {"repo_name": name}

    session = MagicMock()
    session.run = AsyncMock(side_effect=lambda _query: records())
    driver = MagicMock()
    driver.session.return_value.__aenter__ = AsyncMock(return_value=session)
    driver.session.return_value.__aexit__ = AsyncMock(return_value=None)
    with patch("app.graph.queries.get_neo4j_driver", return_value=driver):
        yield names


@pytest.mark.parametrize(
    ("flag", "deletions"), [("1", 0), (None, 1), ("", 1), ("0", 1)]
)
def test_only_the_desktop_app_keeps_graphs_on_startup(
    monkeypatch: pytest.MonkeyPatch, flag: str | None, deletions: int
) -> None:
    if flag is None:
        monkeypatch.delenv("CODEGRAPH_DESKTOP", raising=False)
    else:
        monkeypatch.setenv("CODEGRAPH_DESKTOP", flag)
    initialize, delete_all, close = AsyncMock(), AsyncMock(), AsyncMock()

    async def run_lifespan() -> None:
        async with lifespan(app):
            pass

    with (
        patch("app.main.initialize_database", new=initialize),
        patch("app.main.delete_all_repository_graphs", new=delete_all),
        patch("app.main.close_neo4j_driver", new=close),
    ):
        asyncio.run(run_lifespan())

    assert delete_all.await_count == deletions
    initialize.assert_awaited_once_with()
    close.assert_awaited_once_with()


def test_endpoint_lists_canonical_names_once_in_stored_order(
    desktop: None, stored_names: list[object]
) -> None:
    stored_names.extend(
        [
            "zeta/newest",
            "alpha/older",
            "zeta/newest",
            None,
            7,
            "not-a-repository",
            "owner/repo/extra",
            "owner/<script>",
            " owner/padded ",
            "owner/repo.git",
            "owner/" + "a" * 200,
        ]
    )

    response = TestClient(app).get(ENDPOINT)

    assert response.status_code == 200
    assert response.json() == {"repositories": ["zeta/newest", "alpha/older"]}


def test_endpoint_is_empty_without_graphs(desktop: None, stored_names: list[object]) -> None:
    assert TestClient(app).get(ENDPOINT).json() == {"repositories": []}


def test_endpoint_reports_an_unavailable_database(desktop: None) -> None:
    fetch = AsyncMock(side_effect=ServiceUnavailable("private address"))
    with patch("app.graph.routes.fetch_repository_names", new=fetch):
        response = TestClient(app).get(ENDPOINT)

    assert response.status_code == 503
    assert response.json() == {"detail": "Neo4j is unavailable"}


def test_endpoint_does_not_exist_outside_the_desktop_app(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("CODEGRAPH_DESKTOP", raising=False)
    fetch = AsyncMock()
    with patch("app.graph.routes.fetch_repository_names", new=fetch):
        client = TestClient(app)
        response, unknown = client.get(ENDPOINT), client.get("/api/desktop/unknown")

    assert (response.status_code, response.json()) == (unknown.status_code, unknown.json())
    assert response.status_code == 404
    fetch.assert_not_awaited()


def test_desktop_refuses_unload_cleanup_but_allows_explicit_deletion(desktop: None) -> None:
    delete_graph = AsyncMock()
    with patch("app.graph.routes.delete_repository_graph", new=delete_graph):
        client = TestClient(app)

        cleanup = client.request("DELETE", "/api/repo", json={"repo_name": "owner/repository"})
        assert cleanup.status_code == 403
        delete_graph.assert_not_awaited()

        explicit = client.delete("/api/repositories/owner/repository")
        assert explicit.status_code == 200
        delete_graph.assert_awaited_once_with("owner/repository")


def test_stored_graphs_are_listed_newest_first_without_partial_ones(
    live_neo4j: Driver,
) -> None:
    owner = f"desktop-{uuid4().hex}"

    async def fetch() -> list[str]:
        try:
            return await fetch_repository_names()
        finally:
            await close_neo4j_driver()

    with live_neo4j.session() as session:
        try:
            session.run(
                "UNWIND [['old', 1, true], ['new', 2, true], ['partial', 3, false], "
                "['undated', null, true]] AS row "
                "CREATE (r:Repository {repo_name: $owner + '/' + row[0], "
                "communities_current: row[2]}) "
                "SET r.tokens_updated_at = CASE WHEN row[1] IS NOT NULL "
                "THEN datetime({epochSeconds: row[1]}) END",
                owner=owner,
            ).consume()

            names = [name for name in asyncio.run(fetch()) if name.startswith(owner)]
        finally:
            session.run(
                "MATCH (r:Repository) WHERE r.repo_name STARTS WITH $owner DELETE r",
                owner=owner,
            ).consume()

    assert names == [f"{owner}/new", f"{owner}/old", f"{owner}/undated"]
