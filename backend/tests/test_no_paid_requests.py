"""The default configuration never contacts a paid provider, even with stale keys."""

import asyncio
import hashlib
import hmac
import json
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import httpx
import pytest
from fastapi.testclient import TestClient

from app.agent import graph as agent_graph
from app.agent import hybrid
from app.agent.graph import ask_code_agent, build_repository_tools
from app.agent.source_reading import SourceReading
from app.communities import summarizer
from app.communities.store import FETCH_COMMUNITY_MEMBERS_QUERY
from app.config import Settings, settings
from app.database.driver import close_neo4j_driver
from app.embeddings import generation
from app.graph.schema import initialize_database
from app.graph.writer import (
    CLEAR_EMBEDDINGS_QUERY,
    MERGE_FUNCTIONS_QUERY,
    delete_repository_graph,
)
from app.ingestion.graph_ingestion import apply_repository_changes, rebuild_repository_graph
from app.main import app
from app.paid_api import PaidApiDisabledError
from app.parsing.parser import CodeParser
from app.parsing.source_identity import identify_parsed_source
from ingest_local_repo import ingest_local_repository


REPO = "owner/repository"
SOURCE = (
    "def load_cart():\n    return check_limit()\n\n"
    "def add_item():\n    return check_limit()\n\n"
    "def check_limit():\n    return 'cart is full'\n"
)


@pytest.fixture(autouse=True)
def providers(monkeypatch: pytest.MonkeyPatch):
    """Leave stale keys configured and fail the test if any provider is used."""

    monkeypatch.setattr(settings, "OPENAI_API_KEY", "stale-openai-key")
    monkeypatch.setattr(settings, "ANTHROPIC_API_KEY", "stale-anthropic-key")
    monkeypatch.setattr(settings, "EMBEDDING_CACHE_PATH", "")
    forbidden = {
        name: MagicMock(side_effect=AssertionError(f"{name} was used"))
        for name in ("embedding client", "label client", "chat client", "request")
    }
    monkeypatch.setattr(generation, "AsyncOpenAI", forbidden["embedding client"])
    monkeypatch.setattr(summarizer, "AsyncOpenAI", forbidden["label client"])
    monkeypatch.setattr(agent_graph, "ChatAnthropic", forbidden["chat client"])
    for transport, method in (
        (httpx.AsyncHTTPTransport, "handle_async_request"),
        (httpx.HTTPTransport, "handle_request"),
    ):
        monkeypatch.setattr(transport, method, forbidden["request"])
    yield forbidden
    # Background work logs its errors, so look at what was used instead.
    for used in forbidden.values():
        used.assert_not_called()


@pytest.fixture
def graph(monkeypatch: pytest.MonkeyPatch):
    """Record what is written to Neo4j, and answer the community reads."""

    writes: list[tuple[str, dict]] = []

    async def run(query, **parameters):
        writes.append((query, parameters))
        rows = []
        if query == FETCH_COMMUNITY_MEMBERS_QUERY:
            rows = [
                {"comm_id": 4, "name": name, "file_path": "shop/cart.py", "callers": callers}
                for name, callers in (("add_item", 0), ("check_limit", 2), ("load_cart", 0))
            ]
        return MagicMock(
            consume=AsyncMock(),
            data=AsyncMock(return_value=rows),
            single=AsyncMock(return_value={"was_current": False}),
        )

    async def execute_write(callback):
        return await callback(MagicMock(run=run))

    session = MagicMock(run=run, execute_write=execute_write)

    @asynccontextmanager
    async def open_session():
        yield session

    driver = MagicMock(session=open_session)
    monkeypatch.setattr("app.graph.writer.get_neo4j_driver", lambda: driver)
    monkeypatch.setattr("app.communities.store.get_neo4j_driver", lambda: driver)
    monkeypatch.setattr("app.ingestion.graph_ingestion.run_leiden_clustering", AsyncMock())
    return writes


def _check_stored(writes: list[tuple[str, dict]]) -> None:
    """Check that functions have no vectors and communities have local labels."""

    (functions,) = [
        parameters["batch"] for query, parameters in writes if query == MERGE_FUNCTIONS_QUERY
    ]
    assert [item["name"] for item in functions] == ["load_cart", "add_item", "check_limit"]
    assert all("embedding" not in item for item in functions)
    (communities,) = [
        parameters["communities"] for _, parameters in writes if "communities" in parameters
    ]
    assert communities == [
        {
            "id": 4,
            "name": "shop/cart",
            "description": "3 functions in shop/cart.py. Most called: check_limit.",
        }
    ]


def test_keys_alone_do_not_enable_paid_requests(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ENABLE_PAID_API", raising=False)
    monkeypatch.setenv("OPENAI_API_KEY", "stale")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "stale")
    assert Settings(_env_file=None).ENABLE_PAID_API is False

    monkeypatch.setenv("ENABLE_PAID_API", "true")
    assert Settings(_env_file=None).ENABLE_PAID_API is True


@pytest.mark.parametrize(
    "create_client",
    [
        generation._get_embedding_client,
        summarizer._get_community_label_client,
        agent_graph._get_code_model,
    ],
)
def test_client_factories_refuse_by_default(create_client) -> None:
    with pytest.raises(PaidApiDisabledError, match="ENABLE_PAID_API=true"):
        create_client()


def test_an_existing_client_is_refused_once_paid_requests_are_off(monkeypatch) -> None:
    created = MagicMock()
    monkeypatch.setattr(generation, "AsyncOpenAI", MagicMock(return_value=created))
    generation._create_embedding_client.cache_clear()
    try:
        monkeypatch.setattr(settings, "ENABLE_PAID_API", True)
        assert generation._get_embedding_client() is generation._get_embedding_client() is created
        monkeypatch.setattr(settings, "ENABLE_PAID_API", False)
        with pytest.raises(PaidApiDisabledError):
            generation._get_embedding_client()
    finally:
        generation._create_embedding_client.cache_clear()


def test_embedding_and_agent_entry_points_refuse_by_default() -> None:
    with pytest.raises(PaidApiDisabledError):
        asyncio.run(generation.generate_embeddings(["text"]))
    with pytest.raises(PaidApiDisabledError):
        asyncio.run(ask_code_agent("How does it work?", REPO))
    tools = {tool.name: tool for tool in build_repository_tools(REPO, SourceReading())}
    assert "ENABLE_PAID_API=true" in asyncio.run(
        tools["semantic_code_search"].ainvoke({"query": "a full cart"})
    )


def test_chat_is_unavailable_by_default() -> None:
    with patch("app.agent.routes.ask_code_agent", new=AsyncMock()) as ask:
        response = TestClient(app).post(
            "/api/chat", json={"message": "What calls it?", "repo_name": REPO}
        )

    assert response.status_code == 503
    assert response.json() == {
        "detail": "Chat uses a paid API, which is off. "
        "Set ENABLE_PAID_API=true on the backend to allow it."
    }
    ask.assert_not_awaited()


def test_full_ingestion_completes_and_reports_only_what_it_does(graph, tmp_path) -> None:
    (tmp_path / "shop").mkdir()
    (tmp_path / "shop" / "cart.py").write_text(SOURCE, encoding="utf-8")

    @asynccontextmanager
    async def download(*_args):
        yield tmp_path

    with patch("app.ingestion.repository_ingestion.download_and_extract_repo", new=download):
        response = TestClient(app).post(
            "/api/ingest-repo", json={"url": f"https://github.com/{REPO}"}
        )

    records = [json.loads(line) for line in response.text.splitlines()]
    statuses = [record["status"] for record in records]
    assert records[-1]["progress"] == 100 and "error" not in records[-1]
    assert "Pass 2: Creating Functions (3/3)..." in statuses
    assert not any("embedding" in status.lower() for status in statuses)
    _check_stored(graph)


def test_local_ingestion_completes(graph, tmp_path) -> None:
    (tmp_path / "shop").mkdir()
    (tmp_path / "shop" / "cart.py").write_text(SOURCE, encoding="utf-8")

    assert asyncio.run(ingest_local_repository(tmp_path, REPO)) == 1

    _check_stored(graph)


def test_a_webhook_push_is_applied_and_drops_outdated_vectors(graph, monkeypatch) -> None:
    monkeypatch.setattr(settings, "GITHUB_WEBHOOK_SECRET", "secret")
    body = json.dumps(
        {
            "ref": "refs/heads/main",
            "before": "a" * 40,
            "after": "b" * 40,
            "size": 1,
            "deleted": False,
            "forced": False,
            "repository": {
                "name": "repository",
                "full_name": REPO,
                "default_branch": "main",
                "owner": {"login": "owner"},
            },
            "commits": [
                {"id": "b" * 40, "added": [], "modified": ["shop/cart.py"], "removed": []}
            ],
        }
    ).encode()
    signature = hmac.new(b"secret", body, hashlib.sha256).hexdigest()

    with patch("app.webhooks.pipeline.fetch_raw_file_content", new=AsyncMock(return_value=SOURCE)):
        response = TestClient(app).post(
            "/api/webhooks/github",
            content=body,
            headers={"X-GitHub-Event": "push", "X-Hub-Signature-256": f"sha256={signature}"},
        )

    assert response.json()["status"] == "accepted", response.json()
    queries = [query for query, _ in graph]
    assert queries.index(CLEAR_EMBEDDINGS_QUERY) < queries.index(MERGE_FUNCTIONS_QUERY)
    _check_stored(graph)


def test_turning_paid_requests_off_leaves_no_vectors_in_neo4j(live_neo4j, monkeypatch) -> None:
    repo = f"integration/no-paid-{uuid4().hex}"
    parser = CodeParser()

    async def parse(path: str, source: str):
        return identify_parsed_source(
            await parser.parse_file(path, source.encode()), repository=repo, file_path=path
        )

    def stored() -> dict:
        with live_neo4j.session() as session:
            return session.run(
                "MATCH (f:Function {repo_name: $repo}) "
                "OPTIONAL MATCH (f)-[:IN_COMMUNITY]->(c:Community) "
                "RETURN count(f) AS functions, count(f.embedding) AS embedded, "
                "collect(DISTINCT c.name) AS communities",
                repo=repo,
            ).single(strict=True).data()

    async def embed(texts: list[str]) -> list[list[float]]:
        return [[0.1] * 3 for _ in texts]

    async def run() -> None:
        try:
            await initialize_database()
            cart = await parse("shop/cart.py", SOURCE)
            other = await parse("shop/other.py", "def other():\n    pass\n")
            with (
                patch("app.ingestion.graph_ingestion.generate_embeddings", side_effect=embed) as paid,
                patch("app.ingestion.graph_ingestion.label_and_store_communities", new=AsyncMock()),
            ):
                monkeypatch.setattr(settings, "ENABLE_PAID_API", True)
                await rebuild_repository_graph([cart, other], repo, total_repo_tokens=1)
                assert stored()["embedded"] == 4
                monkeypatch.setattr(settings, "ENABLE_PAID_API", False)
                paid.reset_mock()
                await apply_repository_changes([other], repo, [])
                assert stored()["embedded"] == 0
                # Turned on again, one push must not embed only its own files.
                monkeypatch.setattr(settings, "ENABLE_PAID_API", True)
                await apply_repository_changes([other], repo, [])
                assert stored()["embedded"] == 0
                paid.assert_not_awaited()

            monkeypatch.setattr(settings, "ENABLE_PAID_API", False)
            await rebuild_repository_graph([cart, other], repo, total_repo_tokens=1)
            assert stored()["functions"] == 4 and stored()["embedded"] == 0
            assert "shop/cart" in stored()["communities"]
            text = await hybrid.search_code(repo, ["when is a cart full"], SourceReading())
            assert "def check_limit():" in text
        finally:
            try:
                await delete_repository_graph(repo)
            finally:
                await close_neo4j_driver()

    asyncio.run(run())
