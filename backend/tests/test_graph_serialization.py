"""Tests for graph query projections and API node aliases."""

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

from neo4j import Record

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
    _, separator, projection = GRAPH_QUERY.partition("\nLIMIT 200\nRETURN ")
    assert separator
    assert [line.strip().removesuffix(",") for line in projection.splitlines()] == [
        "elementId(n) AS n_id",
        "labels(n) AS n_labels",
        "n {.*, raw_code: null, embedding: null, symbols: null} AS n_properties",
        "elementId(r) AS r_id",
        "type(r) AS r_type",
        "properties(r) AS r_properties",
        "elementId(m) AS m_id",
        "labels(m) AS m_labels",
        "m {.*, raw_code: null, embedding: null, symbols: null} AS m_properties",
        "n_community.name AS n_community_name",
        "n_community.description AS n_community_description",
        "m_community.name AS m_community_name",
        "m_community.description AS m_community_description",
    ]


def test_graph_read_keeps_the_source_without_a_target_or_relationship() -> None:
    record = Record(
        {
            "n_id": "file_123",
            "n_labels": ["File"],
            "n_properties": {
                "path": "src/a.py",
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
        _node(path="src/a.py", symbols="[1]", raw_code="def a(): ...", embedding=[0.1])
    )

    assert serialized["data"]["path"] == "src/a.py"
    assert not {"symbols", "raw_code", "embedding"} & serialized["data"].keys()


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
