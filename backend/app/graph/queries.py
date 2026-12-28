"""Repository-scoped reads behind the graph dashboard.

Records leave this module as plain data: Neo4j nodes and relationships become
:class:`GraphNode` and :class:`GraphRelationship` values, and how they are laid
out or serialized for a client is decided elsewhere.
"""

from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Any

from neo4j import Record

from app.database.driver import get_neo4j_driver
from app.repositories.names import MAX_REPOSITORY_NAME_LENGTH, normalize_repository_name


# Named one by one because ``.*`` reads every property from disk for each row,
# even those it then drops: file sources, code, embeddings and symbols.
GRAPH_NODE_PROPERTIES = (
    "repo_name",
    "name",
    "path",
    "updated_at",
    "symbols_checked_format",
    "entity_id",
    "qualified_name",
    "file",
    "file_path",
    "language",
    "signature",
    "definition_discriminator",
    "start_line",
    "end_line",
    "start_column",
    "end_column",
    "ambiguous_calls",
    "leiden_community",
    "external",
    "is_external",
)
_GRAPH_NODE_PROJECTION = ", ".join(f".{name}" for name in GRAPH_NODE_PROPERTIES)

# UNION ALL streams the file branch before the distinct function branch.
# OPTIONAL MATCH expands from files, preserving the order functions are first found.
GRAPH_QUERY = f"""
CALL () {{
    MATCH (n:File {{repo_name: $repo_name}})
    RETURN n
    UNION ALL
    MATCH (file:File {{repo_name: $repo_name}})
    OPTIONAL MATCH (file)-[:DEFINES]->(n:Function {{repo_name: $repo_name}})
    WITH DISTINCT n
    WHERE n IS NOT NULL
    RETURN n
}}
OPTIONAL MATCH (n)-[r:DEFINES|CALLS]->(m {{repo_name: $repo_name}})
OPTIONAL MATCH (n:Function)-[:IN_COMMUNITY]->(
    n_community:Community {{repo_name: $repo_name}}
)
OPTIONAL MATCH (m:Function)-[:IN_COMMUNITY]->(
    m_community:Community {{repo_name: $repo_name}}
)
WITH n, r, m, n_community, m_community
LIMIT 200
RETURN elementId(n) AS n_id,
       labels(n) AS n_labels,
       n {{{_GRAPH_NODE_PROJECTION}}} AS n_properties,
       elementId(r) AS r_id,
       type(r) AS r_type,
       properties(r) AS r_properties,
       elementId(m) AS m_id,
       labels(m) AS m_labels,
       m {{{_GRAPH_NODE_PROJECTION}}} AS m_properties,
       n_community.name AS n_community_name,
       n_community.description AS n_community_description,
       m_community.name AS m_community_name,
       m_community.description AS m_community_description
"""

# An ingestion marks its communities current as its last step. Until then the
# graph may be partial, for example because the app quit midway.
REPOSITORY_NAMES_QUERY = """
MATCH (repository:Repository)
WHERE repository.communities_current = true
RETURN repository.repo_name AS repo_name
ORDER BY repository.tokens_updated_at IS NULL,
         repository.tokens_updated_at DESC,
         repo_name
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


def _graph_node(record: Record, key: str) -> GraphNode:
    return GraphNode(
        element_id=record[f"{key}_id"],
        labels=frozenset(record[f"{key}_labels"]),
        # Neo4j never stores nulls: these are properties the node does not have.
        properties={
            name: value
            for name, value in record[f"{key}_properties"].items()
            if value is not None
        },
        community_name=record[f"{key}_community_name"],
        community_description=record[f"{key}_community_description"],
    )


def _graph_relationship(record: Record) -> GraphRelationship:
    return GraphRelationship(
        element_id=record["r_id"],
        type=record["r_type"],
        start_node_id=record["n_id"],
        end_node_id=record["m_id"],
        properties=record["r_properties"],
    )


async def fetch_repository_graph(repo_name: str) -> RepositoryGraph:
    """Read one repository's files, functions, and their relationships."""

    nodes: dict[str, GraphNode] = {}
    relationships: dict[str, GraphRelationship] = {}
    async with get_neo4j_driver().session() as session:
        result = await session.run(GRAPH_QUERY, repo_name=repo_name)
        async for record in result:
            for key in ("n", "m"):
                node_id = record[f"{key}_id"]
                if node_id is not None and node_id not in nodes:
                    nodes[node_id] = _graph_node(record, key)

            relationship_id = record["r_id"]
            if relationship_id is not None and relationship_id not in relationships:
                relationships[relationship_id] = _graph_relationship(record)

    return RepositoryGraph(
        nodes=list(nodes.values()),
        relationships=list(relationships.values()),
    )


def _is_canonical_name(repo_name: object) -> bool:
    if not isinstance(repo_name, str) or len(repo_name) > MAX_REPOSITORY_NAME_LENGTH:
        return False
    try:
        return normalize_repository_name(repo_name) == repo_name
    except ValueError:
        return False


async def fetch_repository_names() -> list[str]:
    """Name each fully ingested repository once, most recently built first.

    Names no request could address are left out.
    """

    async with get_neo4j_driver().session() as session:
        result = await session.run(REPOSITORY_NAMES_QUERY)
        names = [record["repo_name"] async for record in result]
    return list(dict.fromkeys(filter(_is_canonical_name, names)))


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
