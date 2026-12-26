"""Tests for graph query projections and API node aliases."""

import asyncio
import re
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

from neo4j import Driver, Record

from app.graph.queries import (
    GRAPH_QUERY,
    GraphNode,
    RepositoryGraph,
    fetch_repository_graph,
)
from app.graph.view import serialize_node


def _node(
    community_name: str | None = None,
    community_description: str | None = None,
    **properties: object,
) -> GraphNode:
    return GraphNode(
        element_id="func_123",
        labels=frozenset({"Function"}),
        properties=properties,
        community_name=community_name,
        community_description=community_description,
    )


def test_graph_read_returns_only_projected_columns_after_the_limit() -> None:
    assert not re.search(r"\bcollect\s*\(", GRAPH_QUERY, re.I)
    match = re.search(r"\bLIMIT\s+200\s+RETURN\b(.*)", GRAPH_QUERY, re.I | re.S)
    assert match is not None
    projection = match[1].lower()
    assert not re.search(
        r"(?:^|,)\s*(?:[nmr](?:\s+as\s+\w+)?|\*)\s*(?=,|$)", projection
    )
    assert not re.search(r"\bproperties\s*\(\s*[nm]\s*\)", projection)

    omitted = {"source_text", "raw_code", "embedding", "symbols"}
    omitted_name = r"\b(?:source_text|raw_code|embedding|symbols)\b"
    for node in ("n", "m"):
        node_map = re.search(
            rf"\b{node}\s*\{{([^}}]*)\}}\s+as\s+{node}_properties\b", projection
        )
        assert node_map is not None
        null_keys = re.findall(rf"({omitted_name})\s*:\s*null\s*(?=,|$)", node_map[1])
        assert set(null_keys) == omitted

    returned_values = re.sub(rf"{omitted_name}\s*:\s*null\s*(?=[,}}])", "", projection)
    assert not re.search(omitted_name, returned_values)


def test_graph_read_preserves_file_first_rows_at_the_cap(live_neo4j: Driver) -> None:
    repo_name = f"graph-read-order-{uuid4().hex}"
    old_query = """
    MATCH (file:File {repo_name: $repo_name})
    OPTIONAL MATCH (file)-[:DEFINES]->(function:Function {repo_name: $repo_name})
    WITH collect(DISTINCT file) + collect(DISTINCT function) AS repository_nodes
    UNWIND repository_nodes AS n
    OPTIONAL MATCH (n)-[r:DEFINES|CALLS]->(m {repo_name: $repo_name})
    OPTIONAL MATCH (n:Function)-[:IN_COMMUNITY]->(
        n_community:Community {repo_name: $repo_name}
    )
    OPTIONAL MATCH (m:Function)-[:IN_COMMUNITY]->(
        m_community:Community {repo_name: $repo_name}
    )
    RETURN n, r, m,
           n_community.name AS n_community_name,
           n_community.description AS n_community_description,
           m_community.name AS m_community_name,
           m_community.description AS m_community_description
    LIMIT 200
    """

    with live_neo4j.session() as session:
        try:
            session.run(
                """
                UNWIND range(0, 139) AS file_number
                CREATE (file:File {repo_name: $repo_name, path: 'file' + toString(file_number)})
                WITH collect(file) AS files
                UNWIND range(0, 69) AS function_number
                WITH files[69 - function_number] AS first_file,
                     files[139 - function_number] AS second_file, function_number
                CREATE (fn:Function {repo_name: $repo_name, name: 'fn' + toString(function_number)})
                CREATE (first_file)-[:DEFINES]->(fn)<-[:DEFINES]-(second_file)
                WITH collect(fn) AS functions
                UNWIND range(0, 69) AS i
                WITH functions[i] AS caller, functions[(i + 1) % 70] AS next_function,
                     functions[(i + 2) % 70] AS after_next
                CREATE (caller)-[:CALLS]->(next_function), (caller)-[:CALLS]->(after_next)
                """,
                repo_name=repo_name,
            ).consume()
            old_rows = list(session.run(old_query, repo_name=repo_name))
            new_rows = list(session.run(GRAPH_QUERY, repo_name=repo_name))
        finally:
            session.run(
                "MATCH (n {repo_name: $repo_name}) DETACH DELETE n", repo_name=repo_name
            ).consume()

    assert len(old_rows) == 200
    assert "Function" in old_rows[-1]["n"].labels
    assert [row.values("n_id", "r_id", "m_id") for row in new_rows] == [
        [row[key].element_id for key in ("n", "r", "m")] for row in old_rows
    ]


def test_graph_read_keeps_the_source_without_a_target_or_relationship() -> None:
    record = Record(
        {
            "n_id": "file_123",
            "n_labels": ["File"],
            "n_properties": {
                "path": "src/a.py",
                "source_text": None,
                "raw_code": None,
                "embedding": None,
                "symbols": None,
            },
            "n_community_name": None,
            "n_community_description": None,
            "r_id": None,
            "r_type": None,
            "r_properties": None,
            "m_id": None,
            "m_labels": None,
            "m_properties": None,
            "m_community_name": None,
            "m_community_description": None,
        }
    )
    result = MagicMock()
    result.__aiter__.return_value = [record]
    driver = MagicMock()
    session = driver.session.return_value.__aenter__.return_value
    session.run = AsyncMock(return_value=result)

    with patch("app.graph.queries.get_neo4j_driver", return_value=driver):
        graph = asyncio.run(fetch_repository_graph("owner/repo"))

    session.run.assert_awaited_once_with(GRAPH_QUERY, repo_name="owner/repo")
    assert graph == RepositoryGraph(
        nodes=[GraphNode("file_123", frozenset({"File"}), {"path": "src/a.py"})],
        relationships=[],
    )


def test_stored_source_and_symbols_stay_out_of_the_graph_payload() -> None:
    serialized = serialize_node(
        _node(
            path="src/a.py",
            source_text="def a(): ...",
            symbols="[1]",
            raw_code="def a(): ...",
            embedding=[0.1],
        )
    )

    assert serialized["data"]["path"] == "src/a.py"
    assert not {"source_text", "symbols", "raw_code", "embedding"} & serialized["data"].keys()


def test_function_serialization_exposes_leiden_community_alias() -> None:
    node = _node(
        name="process_payment",
        file_path="services/payment.py",
        leiden_community=1,
    )

    serialized = serialize_node(node)

    assert serialized["id"] == "func_123"
    assert serialized["label"] == "process_payment"
    assert serialized["community"] == 1
    assert serialized["community_id"] == 1
    assert serialized["community_name"] == "Cluster #1"
    assert serialized["community_description"] is None
    assert serialized["file_path"] == "services/payment.py"
    assert serialized["data"]["community"] == 1
    assert serialized["data"]["community_id"] == 1
    assert serialized["data"]["community_name"] == "Cluster #1"
    assert serialized["data"]["leiden_community"] == 1


def test_function_serialization_exposes_stored_community_metadata() -> None:
    node = _node(
        community_name="Payment Processing",
        community_description="Coordinates customer payment workflows.",
        name="process_payment",
        file_path="services/payment.py",
        leiden_community=1,
    )

    serialized = serialize_node(node)

    assert serialized["community_name"] == "Payment Processing"
    assert serialized["community_description"] == (
        "Coordinates customer payment workflows."
    )
    assert serialized["data"]["community_name"] == "Payment Processing"


def test_function_serialization_omits_source_and_embedding_from_graph_payload() -> None:
    node = _node(
        name="process_payment",
        file_path="services/payment.py",
        raw_code="def process_payment():\n    return True",
        embedding=[0.1, 0.2],
    )

    serialized = serialize_node(node)

    assert "raw_code" not in serialized
    assert "raw_code" not in serialized["data"]
    assert "embedding" not in serialized
    assert "embedding" not in serialized["data"]


def test_function_serialization_exposes_stable_id_alongside_element_id() -> None:
    node = _node(
        name="validate",
        qualified_name="PaymentService.validate",
        file_path="src/payments.py",
        entity_id="fn:v1:stable",
    )

    serialized = serialize_node(node)

    assert serialized["id"] == "func_123"
    assert serialized["data"]["entity_id"] == "fn:v1:stable"
    assert serialized["data"]["qualified_name"] == "PaymentService.validate"
    assert serialized["label"] == "PaymentService.validate"
