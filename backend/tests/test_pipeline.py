"""Integration tests for Neo4j persistence and FastAPI graph/chat endpoints."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Iterator
from unittest.mock import AsyncMock, patch

import pytest
from fastapi.testclient import TestClient
from neo4j import Driver

from app.agent.code_queries import (
    fetch_definition_sizes,
    fetch_definition_sources,
    fetch_definitions_in_file,
    fetch_possible_callers,
    search_functions_by_embedding,
)
from app.agent.graph import (
    CodeAgentAnswer,
    build_repository_tools,
)
from app.agent.source_reading import OpenedDefinition, SourceReading, Span
from app.database.driver import close_neo4j_driver
from app.embeddings.constants import EMBEDDING_DIMENSIONS
from app.graph.schema import initialize_database
from app.graph.writer import delete_repository_graph
from app.ingestion.graph_ingestion import (
    apply_repository_changes,
    rebuild_repository_graph,
)
from app.main import app
from app.parsing.parse_results import IdentifiedFile
from app.parsing.parser import CodeParser
from app.parsing.source_identity import identify_parsed_source


TEST_FILE_PATH = "TEST_MOCK_FILE.py"
TEST_REPO_NAME = "test/mock-repository"
OTHER_TEST_REPO_NAME = "test/other-repository"
MOCK_FUNC_A_SOURCE = (
    "def mock_func_A():\n"
    "    external_api_call()\n"
    "    return mock_func_B()"
)


def _parse(
    source: str,
    repo_name: str = TEST_REPO_NAME,
    file_path: str = TEST_FILE_PATH,
) -> IdentifiedFile:
    parsed_source = asyncio.run(
        CodeParser().parse_file(file_path, source.encode("utf-8"))
    )
    return identify_parsed_source(
        parsed_source,
        repository=repo_name,
        file_path=file_path,
    )


MOCK_DATA: list[IdentifiedFile] = [
    _parse(MOCK_FUNC_A_SOURCE + "\n\ndef mock_func_B():\n    return True\n")
]


async def _fake_embeddings(texts: list[str]) -> list[list[float]]:
    return [[0.1, 0.2, 0.3] for _ in texts]


TEST_NODE_CLEANUP_QUERY = (
    "MATCH (n) WHERE n.repo_name IN "
    "['test/mock-repository', 'test/other-repository'] "
    "DETACH DELETE n"
)
ORPHAN_EXTERNAL_CLEANUP_QUERY = """
MATCH (function:ExternalFunction {
    name: 'external_api_call',
    repo_name: 'test/mock-repository'
})
WHERE NOT (function)<-[:CALLS]-()
DETACH DELETE function
"""


def _cleanup_test_nodes(driver: Driver) -> None:
    """Delete mock graph data so every database test is isolated."""
    with driver.session() as session:
        session.run(TEST_NODE_CLEANUP_QUERY).consume()
        session.run(ORPHAN_EXTERNAL_CLEANUP_QUERY).consume()


@pytest.fixture
def db_cleanup(live_neo4j: Driver) -> Iterator[Driver]:
    """Clean test nodes before and after each Neo4j integration test."""
    _cleanup_test_nodes(live_neo4j)
    try:
        yield live_neo4j
    finally:
        _cleanup_test_nodes(live_neo4j)


def _save_mock_ast() -> None:
    """Run async graph persistence safely from a synchronous pytest test."""

    async def save() -> None:
        try:
            await rebuild_repository_graph(
                MOCK_DATA,
                repo_name=TEST_REPO_NAME,
                total_repo_tokens=1,
            )
        finally:
            await close_neo4j_driver()

    with patch(
        "app.ingestion.graph_ingestion.generate_embeddings",
        side_effect=_fake_embeddings,
    ), patch(
        "app.ingestion.graph_ingestion.run_leiden_clustering",
        new=AsyncMock(),
    ), patch(
        "app.ingestion.graph_ingestion.label_and_store_communities",
        new=AsyncMock(),
    ):
        asyncio.run(save())


def test_neo4j_ast_write(db_cleanup: Driver) -> None:
    """Persist mock AST data through explicit transactions and verify the graph."""
    _save_mock_ast()

    with db_cleanup.session() as session:
        file_count = session.run(
            "MATCH (file:File {path: $path, repo_name: $repo_name}) "
            "RETURN count(file) AS count",
            path=TEST_FILE_PATH,
            repo_name=TEST_REPO_NAME,
        ).single(strict=True)["count"]
        function_count = session.run(
            "MATCH (function:Function {file: $path, repo_name: $repo_name}) "
            "RETURN count(function) AS count",
            path=TEST_FILE_PATH,
            repo_name=TEST_REPO_NAME,
        ).single(strict=True)["count"]
        calls_count = session.run(
            "MATCH (:Function {name: 'mock_func_A', file: $path, "
            "repo_name: $repo_name})"
            "-[calls:CALLS]->"
            "(:Function {name: 'mock_func_B', file: $path, "
            "repo_name: $repo_name}) "
            "RETURN count(calls) AS count",
            path=TEST_FILE_PATH,
            repo_name=TEST_REPO_NAME,
        ).single(strict=True)["count"]
        external_count = session.run(
            "MATCH (function:ExternalFunction {"
            "name: 'external_api_call', repo_name: $repo_name, "
            "is_external: true}) WHERE NOT function:Function "
            "RETURN count(function) AS count",
            repo_name=TEST_REPO_NAME,
        ).single(strict=True)["count"]
        identified_count = session.run(
            "MATCH (function:Function {repo_name: $repo_name}) "
            "WHERE function.entity_id STARTS WITH 'fn:v1:' "
            "RETURN count(function) AS count",
            repo_name=TEST_REPO_NAME,
        ).single(strict=True)["count"]
        stored_source = session.run(
            "MATCH (function:Function {name: 'mock_func_A', "
            "repo_name: $repo_name}) RETURN function.raw_code AS raw_code",
            repo_name=TEST_REPO_NAME,
        ).single(strict=True)["raw_code"]

    assert file_count == 1
    assert function_count == 2
    assert calls_count == 1
    assert external_count == 1
    assert identified_count == 2
    assert stored_source == MOCK_FUNC_A_SOURCE


def test_api_graph_endpoint(db_cleanup: Driver) -> None:
    """Expose persisted mock AST data in the React Flow graph response."""
    _save_mock_ast()
    with patch("app.main.delete_all_repository_graphs", new=AsyncMock()):
        with TestClient(app) as client:
            response = client.get(
                "/api/graph",
                params={"repo_name": TEST_REPO_NAME},
            )
            payload = response.json()
            function_node = next(
                node
                for node in payload["nodes"]
                if node.get("label") == "mock_func_A"
            )
            source_response = client.get(
                f"/api/node/{function_node['id']}/code",
                params={"repo_name": TEST_REPO_NAME},
            )

    assert response.status_code == 200
    assert isinstance(payload.get("nodes"), list)
    assert isinstance(payload.get("edges"), list)
    assert any(
        node.get("label") == TEST_FILE_PATH
        or node.get("data", {}).get("label") == TEST_FILE_PATH
        for node in payload["nodes"]
    )
    assert source_response.status_code == 200
    assert source_response.json() == {
        "code": MOCK_FUNC_A_SOURCE,
        "file_path": TEST_FILE_PATH,
        "name": "mock_func_A",
    }


def test_delete_repository_graph_removes_only_scoped_nodes(
    db_cleanup: Driver,
) -> None:
    """Delete the live test repository graph without touching other scopes."""

    _save_mock_ast()

    async def delete() -> None:
        try:
            await delete_repository_graph(TEST_REPO_NAME)
        finally:
            await close_neo4j_driver()

    asyncio.run(delete())
    with db_cleanup.session() as session:
        remaining_nodes = session.run(
            "MATCH (node {repo_name: $repo_name}) RETURN count(node) AS count",
            repo_name=TEST_REPO_NAME,
        ).single(strict=True)["count"]

    assert remaining_nodes == 0


def test_api_graph_is_blank_without_repository_scope() -> None:
    """Do not query Neo4j or expose legacy nodes before repository selection."""

    graph_fetch = AsyncMock(return_value={"nodes": ["legacy"], "edges": []})
    with patch("app.graph.routes.fetch_graph_view", new=graph_fetch):
        response = TestClient(app).get("/api/graph")

    assert response.status_code == 200
    assert response.json() == {"nodes": [], "edges": []}
    graph_fetch.assert_not_awaited()


def test_api_graph_passes_normalized_repository_scope() -> None:
    """Fetch only the graph associated with the requested repository."""

    expected = {"nodes": [{"id": "scoped"}], "edges": []}
    graph_fetch = AsyncMock(return_value=expected)
    with patch("app.graph.routes.fetch_graph_view", new=graph_fetch):
        response = TestClient(app).get(
            "/api/graph",
            params={"repo_name": " test/mock-repository "},
        )

    assert response.status_code == 200
    assert response.json() == expected
    graph_fetch.assert_awaited_once_with(TEST_REPO_NAME)


@pytest.mark.parametrize(
    "repo_name",
    ["not-a-repository", "owner/repository/extra", "owner/repo name"],
)
def test_api_graph_rejects_invalid_repository_scope(repo_name: str) -> None:
    graph_fetch = AsyncMock()
    with patch("app.graph.routes.fetch_graph_view", new=graph_fetch):
        response = TestClient(app).get(
            "/api/graph",
            params={"repo_name": repo_name},
        )

    assert response.status_code == 422
    assert response.json()["detail"][0]["loc"] == ["query", "repo_name"]
    graph_fetch.assert_not_awaited()


def test_api_node_code_is_repository_scoped() -> None:
    """Fetch source by graph node ID without exposing another repository."""

    expected = {
        "code": "def mock_func_A():\n    return True",
        "file_path": TEST_FILE_PATH,
        "name": "mock_func_A",
    }
    source_fetch = AsyncMock(return_value=expected)
    with patch("app.graph.routes.fetch_node_code", new=source_fetch):
        response = TestClient(app).get(
            "/api/node/4%3Aabc%3A12/code",
            params={"repo_name": " test/mock-repository "},
        )

    assert response.status_code == 200
    assert response.json() == expected
    source_fetch.assert_awaited_once_with("4:abc:12", TEST_REPO_NAME)


def test_api_node_code_returns_404_for_unknown_definition() -> None:
    source_fetch = AsyncMock(return_value=None)
    with patch("app.graph.routes.fetch_node_code", new=source_fetch):
        response = TestClient(app).get(
            "/api/node/missing/code",
            params={"repo_name": TEST_REPO_NAME},
        )

    assert response.status_code == 404
    assert response.json()["detail"] == (
        "Source code was not found for this definition"
    )


def test_api_node_code_requires_repository_scope() -> None:
    source_fetch = AsyncMock()
    with patch("app.graph.routes.fetch_node_code", new=source_fetch):
        response = TestClient(app).get("/api/node/function-id/code")

    assert response.status_code == 422
    source_fetch.assert_not_awaited()


def test_api_node_code_rejects_blank_node_id() -> None:
    source_fetch = AsyncMock()
    with patch("app.graph.routes.fetch_node_code", new=source_fetch):
        response = TestClient(app).get(
            "/api/node/%20/code",
            params={"repo_name": TEST_REPO_NAME},
        )

    assert response.status_code == 422
    assert response.json()["detail"][0]["loc"] == ["path", "node_id"]
    source_fetch.assert_not_awaited()


def test_api_chat_endpoint(paid_api: None) -> None:
    """Return the mocked LangGraph result without calling Claude."""
    client = TestClient(app)

    with patch(
        "app.agent.routes.ask_code_agent",
        new=AsyncMock(
            return_value=CodeAgentAnswer(
                answer="Mocked LangGraph response",
                source=SourceReading(
                    definitions=[
                        OpenedDefinition(
                            node_id="4:abc:12",
                            kind="function",
                            name="Session.send",
                            file_path="src/sessions.py",
                            span=Span((10, 4), (42, 20)),
                            tokens=312,
                        )
                    ],
                    file_tokens={"src/sessions.py": 2_000},
                ),
            )
        ),
    ):
        response = client.post(
            "/api/chat",
            json={
                "message": "What calls mock_func?",
                "repo_name": TEST_REPO_NAME,
            },
        )

    assert response.status_code == 200
    assert response.json() == {
        "response": "Mocked LangGraph response",
        "source": {
            "definitions": [
                {
                    "node_id": "4:abc:12",
                    "kind": "function",
                    "name": "Session.send",
                    "file_path": "src/sessions.py",
                    "start_line": 10,
                    "end_line": 42,
                    "tokens": 312,
                }
            ],
            "tokens_used": 312,
            "token_limit": 5_000,
            "limit_reached": False,
            "turn_limit_reached": False,
        },
    }


def test_api_chat_rejects_unscoped_frontend_payload() -> None:
    """Keep the required repository context visible in the API contract."""

    code_agent = AsyncMock(return_value="This must not be called")
    with patch("app.agent.routes.ask_code_agent", new=code_agent):
        response = TestClient(app).post(
            "/api/chat",
            json={"message": "What calls mock_func?"},
        )

    assert response.status_code == 422
    assert response.json()["detail"][0]["loc"] == ["body", "repo_name"]
    code_agent.assert_not_awaited()


def test_blast_radius_does_not_cross_repository_boundaries(
    db_cleanup: Driver,
) -> None:
    """Return callers from repository A without leaking repository B."""

    shared_source = "\n\ndef shared_target():\n    pass\n"
    repository_a = [
        _parse("def caller_from_a():\n    shared_target()" + shared_source)
    ]
    repository_b = [
        _parse(
            "def caller_from_b():\n    shared_target()" + shared_source,
            repo_name=OTHER_TEST_REPO_NAME,
        )
    ]

    async def save_and_query() -> tuple[dict[str, object], dict[str, object]]:
        try:
            await rebuild_repository_graph(
                repository_b,
                OTHER_TEST_REPO_NAME,
                total_repo_tokens=1,
            )
            await rebuild_repository_graph(
                repository_a,
                TEST_REPO_NAME,
                total_repo_tokens=1,
            )
            blast_radius_a, blast_radius_b = (
                next(
                    graph_tool
                    for graph_tool in build_repository_tools(
                        repo_name, SourceReading()
                    )
                    if graph_tool.name == "query_graph_blast_radius"
                )
                for repo_name in (TEST_REPO_NAME, OTHER_TEST_REPO_NAME)
            )
            result_a = await blast_radius_a.ainvoke(
                {"function_name": "shared_target"}
            )
            result_b = await blast_radius_b.ainvoke(
                {"function_name": "shared_target"}
            )
            return json.loads(result_a), json.loads(result_b)
        finally:
            await close_neo4j_driver()

    with patch(
        "app.ingestion.graph_ingestion.generate_embeddings",
        side_effect=_fake_embeddings,
    ), patch(
        "app.ingestion.graph_ingestion.run_leiden_clustering",
        new=AsyncMock(),
    ), patch(
        "app.ingestion.graph_ingestion.label_and_store_communities",
        new=AsyncMock(),
    ):
        payload_a, payload_b = asyncio.run(save_and_query())
    caller_names_a = {
        caller["caller"]
        for caller in payload_a["callers"]
        if isinstance(caller, dict)
    }
    caller_names_b = {
        caller["caller"]
        for caller in payload_b["callers"]
        if isinstance(caller, dict)
    }
    assert "caller_from_a" in caller_names_a
    assert "caller_from_b" not in caller_names_a
    assert "caller_from_b" in caller_names_b
    assert "caller_from_a" not in caller_names_b


def test_agent_finds_and_reads_definitions_in_its_own_repository(
    db_cleanup: Driver,
) -> None:
    """Run the real name and source queries, including an ambiguous name."""

    alpha_source = "def send(self):\n        return 'alpha'"
    source = (
        f"class Alpha:\n    {alpha_source}\n\n"
        "class Beta:\n    def send(self):\n        return 'beta'\n\n"
        "def resend():\n    return 'again'\n"
    )
    repository = [
        _parse(source, file_path="src/a.py"),
        _parse("def SEND():\n    return 'upper'\n", file_path="src/b.py"),
        _parse(
            "LIMIT = 42\nclass Config:\n    timeout = 17\n    retries = 2\n"
            "SIZE = 100\ndef start(): pass\ndef stop(): pass\n",
            file_path="src/config.py",
        ),
    ]
    other_repository = [
        _parse(
            "def send():\n    return 'other'\n\ndef secret():\n    pass\nLIMIT = 99\n",
            repo_name=OTHER_TEST_REPO_NAME,
        )
    ]
    reading = SourceReading()

    async def save_and_query() -> tuple[dict[str, str], list[dict[str, object]]]:
        try:
            await rebuild_repository_graph(repository, TEST_REPO_NAME, total_repo_tokens=1)
            await rebuild_repository_graph(
                other_repository, OTHER_TEST_REPO_NAME, total_repo_tokens=1
            )
            tools = {
                tool.name: tool
                for tool in build_repository_tools(TEST_REPO_NAME, reading)
            }
            find = tools["find_definitions_by_name"]

            async def read(**request: object) -> str:
                return await tools["read_definitions"].ainvoke({"definitions": [request]})

            outputs = {
                "in_file": await tools["list_definitions_in_file"].ainvoke(
                    {"file_path": "src/a.py"}
                ),
                "found": await find.ainvoke({"name": "send"}),
                "ambiguous": await read(name="send"),
                "by_line": await read(
                    name="send", file_path="src/a.py", start_line=2
                ),
                "by_qualified_name": await read(name="Beta.send"),
                "wrong_file": await read(name="Beta.send", file_path="src/b.py"),
                "other_repository": await read(name="secret"),
                "class": await find.ainvoke({"name": "Config"}),
                "variables": await tools["read_definitions"].ainvoke(
                    {"definitions": [{"name": "LIMIT"}, {"name": "Config.timeout"}]}
                ),
            }
            assert await fetch_definitions_in_file(TEST_REPO_NAME, "src/config.py", limit=1) == [
                {"kind": "constant", "name": "LIMIT", "start_line": 1},
                {"kind": "class attribute", "name": "Config.timeout", "start_line": 3},
                {"kind": "function", "name": "start", "start_line": 6},
            ]
            candidates = await fetch_definition_sources(
                TEST_REPO_NAME, [{"name": "missing"}, {"name": "send"}], limit=5
            )
            return outputs, candidates
        finally:
            await close_neo4j_driver()

    with patch(
        "app.ingestion.graph_ingestion.generate_embeddings",
        side_effect=_fake_embeddings,
    ), patch(
        "app.ingestion.graph_ingestion.run_leiden_clustering",
        new=AsyncMock(),
    ), patch(
        "app.ingestion.graph_ingestion.label_and_store_communities",
        new=AsyncMock(),
    ):
        outputs, candidates = asyncio.run(save_and_query())

    assert outputs["in_file"] == (
        "Definitions in src/a.py:\n"
        "Functions:\n"
        "- Alpha.send (line 2)\n"
        "- Beta.send (line 6)\n"
        "- resend (line 9)"
    )
    assert outputs["found"] == (
        'Definitions matching "send":\n'
        "- function Alpha.send(self) (src/a.py:2-3)\n"
        "- function Beta.send(self) (src/a.py:6-7)\n"
        "- function SEND() (src/b.py:1-2)\n"
        "- function resend() (src/a.py:9-10)"
    )
    assert "Several definitions match send" in outputs["ambiguous"]
    assert "Alpha.send(self) (src/a.py:2-3)" in outputs["ambiguous"]
    assert "Beta.send(self) (src/a.py:6-7)" in outputs["ambiguous"]
    assert "SEND" not in outputs["ambiguous"]
    assert [
        (candidate["request_index"], candidate["code"]) for candidate in candidates
    ] == [(1, None), (1, None)]
    assert outputs["by_line"].endswith(f":\n{alpha_source}")
    assert outputs["by_qualified_name"].endswith("return 'beta'")
    assert outputs["wrong_file"].startswith("[1] No stored definition matches")
    assert outputs["other_repository"].startswith("[1] No stored definition matches")

    assert outputs["class"] == (
        'Definitions matching "Config":\n'
        "- class attribute Config.retries (src/config.py:4-4)\n"
        "- class attribute Config.timeout (src/config.py:3-3)"
    )
    assert "LIMIT = 42" in outputs["variables"]
    assert "LIMIT = 99" not in outputs["variables"]
    assert "timeout = 17" in outputs["variables"]
    assert [(item.kind, item.name) for item in reading.definitions] == [
        ("function", "Alpha.send"),
        ("function", "Beta.send"),
        ("constant", "LIMIT"),
        ("class attribute", "Config.timeout"),
    ]
    with db_cleanup.session() as session:
        stored_ids = session.run(
            "MATCH (fn:Function {repo_name: $repo_name, name: 'send'}) "
            "RETURN elementId(fn) ORDER BY fn.start_line",
            repo_name=TEST_REPO_NAME,
        ).value()
    assert [item.node_id for item in reading.definitions[:2]] == stored_ids


def test_agent_queries_read_scope_and_possible_callers(db_cleanup: Driver) -> None:
    """Measure files and list unresolved calls, from one repository only."""

    outer_source = "def outer():\n    def inner():\n        return 1\n    return inner()"
    last_source = "def last():\n    return 'é'"
    repository = [
        _parse(f"{outer_source}\n\n{last_source}\n", file_path="src/a.py"),
        _parse(
            "class Alpha:\n    def send(self):\n        pass\n\n"
            "class Beta:\n    def send(self):\n        pass\n",
            file_path="src/b.py",
        ),
        _parse(
            "def caller(client):\n    client.send()\n    client.post()\n",
            file_path="src/c.py",
        ),
        # The bare name is bound by two conditional definitions.
        _parse(
            "if flag:\n    def send(): pass\nelse:\n    def send(): pass\n"
            "def chooser():\n    send()\n",
            file_path="src/d.py",
        ),
        _parse(
            "from src.b import Alpha\n\ndef direct():\n    Alpha().send()\n",
            file_path="src/e.py",
        ),
    ]
    other_repository = [
        _parse(
            "class Alpha:\n    def send(self):\n        pass\n\n"
            "class Beta:\n    def send(self):\n        pass\n\n"
            "def intruder(client):\n    client.send()\n",
            repo_name=OTHER_TEST_REPO_NAME,
            file_path="src/a.py",
        )
    ]
    reading = SourceReading()

    async def save_and_query():
        try:
            await rebuild_repository_graph(repository, TEST_REPO_NAME, total_repo_tokens=1)
            await rebuild_repository_graph(
                other_repository, OTHER_TEST_REPO_NAME, total_repo_tokens=1
            )
            tools = {
                tool.name: tool
                for tool in build_repository_tools(TEST_REPO_NAME, reading)
            }
            return (
                await fetch_definition_sizes(TEST_REPO_NAME, ["src/a.py"]),
                await fetch_possible_callers(TEST_REPO_NAME, "send", limit=5),
                await tools["read_definitions"].ainvoke(
                    {"definitions": [{"name": name} for name in ("last", "outer", "inner")]}
                ),
                await tools["read_definitions"].ainvoke({"definitions": [{"name": ""}]}),
                await tools["query_graph_blast_radius"].ainvoke(
                    {"function_name": "send"}
                ),
            )
        finally:
            await close_neo4j_driver()

    with patch(
        "app.ingestion.graph_ingestion.generate_embeddings",
        side_effect=_fake_embeddings,
    ), patch(
        "app.ingestion.graph_ingestion.run_leiden_clustering",
        new=AsyncMock(),
    ), patch(
        "app.ingestion.graph_ingestion.label_and_store_communities",
        new=AsyncMock(),
    ):
        sizes, possible_callers, source, invalid, blast_radius = asyncio.run(save_and_query())

    assert sorted(size["characters"] for size in sizes) == sorted(
        map(len, ["def inner():\n        return 1", outer_source, last_source])
    )
    assert possible_callers == [
        {"caller": "caller", "file_path": "src/c.py", "start_line": 1},
        {"caller": "chooser", "file_path": "src/d.py", "start_line": 5},
    ]
    payload = json.loads(blast_radius)
    assert [row["caller"] for row in payload["callers"]] == ["direct"]
    assert payload["possible callers (unconfirmed)"] == possible_callers

    assert "[3] The source of function outer.inner() (src/a.py:2-3) was already provided" in source
    assert [function.name for function in reading.definitions] == ["last", "outer"]
    # inner is part of outer, so it is not counted again.
    assert reading.file_tokens == {
        "src/a.py": (len(outer_source) + len(last_source)) // 4
    }
    assert invalid.startswith("[1] Invalid request: name")


def test_initialize_database_creates_function_identity_constraint(
    live_neo4j: Driver,
) -> None:
    """The entity_id uniqueness constraint is accepted by the live database."""

    async def initialize() -> None:
        try:
            await initialize_database()
        finally:
            await close_neo4j_driver()

    asyncio.run(initialize())
    with live_neo4j.session() as session:
        constraint = session.run(
            "SHOW CONSTRAINTS YIELD name, type, labelsOrTypes, properties "
            "WHERE name = 'function_entity_id' "
            "RETURN type, labelsOrTypes, properties"
        ).single()

    assert constraint is not None
    assert constraint["labelsOrTypes"] == ["Function"]
    assert constraint["properties"] == ["entity_id"]


def test_incremental_update_keeps_identity_and_incoming_edges(
    db_cleanup: Driver,
) -> None:
    """A body edit keeps the node; removed definitions and files disappear."""

    library_path = "src/library.py"
    first_version = [
        _parse(
            "def target():\n    pass\n\ndef removed():\n    pass\n",
            file_path=library_path,
        ),
        _parse(
            "from src.library import target\n\ndef caller():\n    target()\n",
            file_path="src/app.py",
        ),
        _parse("def obsolete():\n    pass\n", file_path="src/obsolete.py"),
    ]
    second_version = [
        _parse("def target():\n    return 1\n", file_path=library_path)
    ]
    target_id = second_version[0].functions[0].entity_id
    assert target_id == first_version[0].functions[0].entity_id

    async def save() -> None:
        try:
            await rebuild_repository_graph(
                first_version, TEST_REPO_NAME, total_repo_tokens=1
            )
            await apply_repository_changes(
                second_version,
                TEST_REPO_NAME,
                deleted_file_paths=["src/obsolete.py"],
            )
        finally:
            await close_neo4j_driver()

    with patch(
        "app.ingestion.graph_ingestion.generate_embeddings",
        side_effect=_fake_embeddings,
    ), patch(
        "app.ingestion.graph_ingestion.run_leiden_clustering",
        new=AsyncMock(),
    ), patch(
        "app.ingestion.graph_ingestion.label_and_store_communities",
        new=AsyncMock(),
    ):
        asyncio.run(save())

    with db_cleanup.session() as session:
        functions = session.run(
            "MATCH (function:Function {repo_name: $repo_name}) "
            "RETURN function.qualified_name AS name, "
            "function.entity_id AS entity_id, function.raw_code AS raw_code "
            "ORDER BY name",
            repo_name=TEST_REPO_NAME,
        ).data()
        files = session.run(
            "MATCH (file:File {repo_name: $repo_name}) "
            "RETURN file.path AS path ORDER BY path",
            repo_name=TEST_REPO_NAME,
        ).value()
        incoming = session.run(
            "MATCH (:Function {repo_name: $repo_name, name: 'caller'})"
            "-[call:CALLS]->(target:Function {entity_id: $target_id}) "
            "RETURN call.resolution AS resolution",
            repo_name=TEST_REPO_NAME,
            target_id=target_id,
        ).value()

    assert [function["name"] for function in functions] == ["caller", "target"]
    assert functions[1]["entity_id"] == target_id
    assert functions[1]["raw_code"] == "def target():\n    return 1"
    assert files == ["src/app.py", library_path]
    assert incoming == ["import"]



def test_semantic_search_is_not_crowded_out_by_another_repository(
    db_cleanup: Driver,
) -> None:
    """Closer functions in a larger repository do not use up the result limit."""

    def embedding(offset: float) -> list[float]:
        return [1.0, offset] + [0.0] * (EMBEDDING_DIMENSIONS - 2)

    functions = [
        {"repo_name": repo_name, "name": f"function_{index}", "embedding": vector}
        for repo_name, count, vector in (
            (OTHER_TEST_REPO_NAME, 30, embedding(0.0)),
            (TEST_REPO_NAME, 2, embedding(1.0)),
        )
        for index in range(count)
    ]

    async def search() -> list[dict[str, object]]:
        try:
            await initialize_database()
            with db_cleanup.session() as session:
                session.run(
                    "UNWIND $functions AS function "
                    "CREATE (fn:Function) SET fn = function",
                    functions=functions,
                ).consume()
            return await search_functions_by_embedding(
                TEST_REPO_NAME,
                embedding(0.0),
                top_k=5,
            )
        finally:
            await close_neo4j_driver()

    matches = asyncio.run(search())

    assert {match["function_name"] for match in matches} == {
        "function_0",
        "function_1",
    }
