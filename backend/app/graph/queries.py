"""Repository-scoped reads behind the graph dashboard.

Records leave this module as plain data: Neo4j nodes and relationships become
:class:`GraphNode` and :class:`GraphRelationship` values, and how they are laid
out or serialized for a client is decided elsewhere.
"""

from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Any

from neo4j.graph import Relationship

from app.database.driver import get_neo4j_driver


# A file repeats on the row of each function it defines, so stored source and
# vectors are left out here instead of being sent once per row.
GRAPH_QUERY = """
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
RETURN elementId(n) AS n_id,
       labels(n) AS n_labels,
       n {.*, source_text: null, raw_code: null, symbols: null, embedding: null}
           AS n_properties,
       r,
       elementId(m) AS m_id,
       labels(m) AS m_labels,
       m {.*, source_text: null, raw_code: null, symbols: null, embedding: null}
           AS m_properties,
       n_community.name AS n_community_name,
       n_community.description AS n_community_description,
       m_community.name AS m_community_name,
       m_community.description AS m_community_description
LIMIT 200
"""

NODE_CODE_QUERY = """
MATCH (definition:Function|Variable {repo_name: $repo_name})
WHERE elementId(definition) = $node_id
RETURN definition.raw_code AS code,
       definition.file_path AS file_path,
       definition.name AS name
LIMIT 1
"""

FILE_SOURCE_QUERY = """
MATCH (file:File {repo_name: $repo_name})
WHERE elementId(file) = $node_id
RETURN file.source_text AS source_text,
       file.path AS file_path
LIMIT 1
"""


@dataclass(frozen=True, slots=True)
class GraphNode:
    """One stored node with the community it belongs to, if any."""

    element_id: str
    labels: frozenset[str]
    properties: dict[str, Any]
    community_name: str | None = None
    community_description: str | None = None


@dataclass(frozen=True, slots=True)
class GraphRelationship:
    """One stored directed relationship between two nodes."""

    element_id: str
    type: str
    start_node_id: str
    end_node_id: str
    properties: dict[str, Any]


@dataclass(frozen=True, slots=True)
class RepositoryGraph:
    """The distinct nodes and relationships of one repository, in query order."""

    nodes: list[GraphNode]
    relationships: list[GraphRelationship]


def _graph_relationship(relationship: Relationship) -> GraphRelationship:
    return GraphRelationship(
        element_id=relationship.element_id,
        type=relationship.type,
        start_node_id=relationship.start_node.element_id,
        end_node_id=relationship.end_node.element_id,
        properties=dict(relationship),
    )


async def fetch_repository_graph(repo_name: str) -> RepositoryGraph:
    """Read one repository's files, functions, and their relationships."""

    nodes: dict[str, GraphNode] = {}
    relationships: dict[str, GraphRelationship] = {}
    async with get_neo4j_driver().session() as session:
        result = await session.run(GRAPH_QUERY, repo_name=repo_name)
        async for record in result:
            for node in ("n", "m"):
                element_id = record[f"{node}_id"]
                if element_id is not None and element_id not in nodes:
                    nodes[element_id] = GraphNode(
                        element_id=element_id,
                        labels=frozenset(record[f"{node}_labels"]),
                        properties=record[f"{node}_properties"],
                        community_name=record[f"{node}_community_name"],
                        community_description=record[f"{node}_community_description"],
                    )

            relationship = record["r"]
            if (
                isinstance(relationship, Relationship)
                and relationship.element_id not in relationships
            ):
                relationships[relationship.element_id] = _graph_relationship(
                    relationship
                )

    return RepositoryGraph(
        nodes=list(nodes.values()),
        relationships=list(relationships.values()),
    )


async def fetch_node_code(
    node_id: str,
    repo_name: str,
) -> dict[str, str] | None:
    """Fetch one definition's source without adding it to the graph payload."""

    async with get_neo4j_driver().session() as session:
        result = await session.run(
            NODE_CODE_QUERY,
            node_id=node_id,
            repo_name=repo_name,
        )
        record = await result.single()
    if record is None:
        return None
    return {
        "code": record["code"] or "",
        "file_path": record["file_path"] or "",
        "name": record["name"] or "",
    }


async def fetch_file_excerpt(
    node_id: str,
    repo_name: str,
    start_line: int,
    end_line: int,
) -> dict[str, str] | None:
    """Fetch the exact lines ``start_line`` to ``end_line`` of one stored file.

    Lines are 1-based, inclusive and separated by ``\\n`` alone, like stored
    definition spans. Returns ``None`` if the file, its source or any requested
    line is not stored.
    """

    async with get_neo4j_driver().session() as session:
        result = await session.run(
            FILE_SOURCE_QUERY,
            node_id=node_id,
            repo_name=repo_name,
        )
        record = await result.single()
    # Files ingested before source was stored have none.
    if record is None or record["source_text"] is None:
        return None
    lines = record["source_text"].split("\n")
    if end_line > len(lines) - (lines[-1] == ""):
        return None
    return {
        "code": "\n".join(lines[start_line - 1 : end_line]),
        "file_path": record["file_path"],
        "name": PurePosixPath(record["file_path"]).name,
    }
