"""Tests for idempotent Neo4j schema initialization."""

import asyncio
import importlib
from unittest.mock import AsyncMock, MagicMock, patch

from neo4j import Driver

from app.database.driver import close_neo4j_driver
from app.embeddings.constants import (
    EMBEDDING_DIMENSIONS,
    FUNCTION_EMBEDDING_INDEX,
    LOCAL_FUNCTION_EMBEDDING_INDEX,
)
from app.graph import schema


def test_initialize_database_creates_and_awaits_indexes() -> None:
    result = MagicMock()
    result.consume = AsyncMock()
    session = MagicMock()
    session.run = AsyncMock(return_value=result)
    session_context = MagicMock()
    session_context.__aenter__ = AsyncMock(return_value=session)
    session_context.__aexit__ = AsyncMock(return_value=None)
    driver = MagicMock()
    driver.session.return_value = session_context

    with patch.object(schema, "get_neo4j_driver", return_value=driver):
        asyncio.run(schema.initialize_database())

    expected_queries = [
        *schema.DATABASE_INDEX_QUERIES,
        schema.AWAIT_INDEXES_QUERY,
        schema.DROP_UNFILTERED_VECTOR_INDEX_QUERY,
    ]
    assert [call.args[0] for call in session.run.await_args_list] == expected_queries
    assert result.consume.await_count == len(expected_queries)
    driver.session.assert_called_once_with()


def test_function_qualified_name_index_is_scoped_to_repository() -> None:
    assert (
        "CREATE INDEX func_repo_qualified_name IF NOT EXISTS "
        "FOR (fn:Function) ON (fn.repo_name, fn.qualified_name)"
    ) in schema.DATABASE_INDEX_QUERIES


def test_vector_index_matches_the_embedding_contract() -> None:
    vector_index_query = schema.DATABASE_INDEX_QUERIES[-1]

    assert f"VECTOR INDEX `{FUNCTION_EMBEDDING_INDEX}`" in vector_index_query
    assert f"`vector.dimensions`: {EMBEDDING_DIMENSIONS}," in vector_index_query


def test_importing_the_schema_module_does_not_connect() -> None:
    with (
        patch("neo4j.GraphDatabase.driver") as sync_driver,
        patch("neo4j.AsyncGraphDatabase.driver") as async_driver,
    ):
        importlib.reload(schema)

    sync_driver.assert_not_called()
    async_driver.assert_not_called()


def test_initialize_database_replaces_the_unfiltered_vector_index(
    live_neo4j: Driver,
) -> None:
    """A database set up before repository filtering gets the filterable index."""

    async def initialize_twice() -> None:
        try:
            await schema.initialize_database()
            await schema.initialize_database()
        finally:
            await close_neo4j_driver()

    with live_neo4j.session() as session:
        session.run(
            "CREATE VECTOR INDEX function_embeddings IF NOT EXISTS "
            "FOR (fn:Function) ON (fn.embedding) "
            "OPTIONS {indexConfig: {`vector.dimensions`: 1536, "
            "`vector.similarity_function`: 'cosine'}}"
        ).consume()

    asyncio.run(initialize_twice())

    with live_neo4j.session() as session:
        vector_indexes = session.run(
            "SHOW INDEXES YIELD name, type, state, labelsOrTypes, properties "
            "WHERE type = 'VECTOR' AND labelsOrTypes = ['Function'] "
            "RETURN name, state, properties ORDER BY name"
        ).data()

    assert vector_indexes == [
        {
            "name": FUNCTION_EMBEDDING_INDEX,
            "state": "ONLINE",
            "properties": ["embedding", "repo_name"],
        },
        {
            "name": LOCAL_FUNCTION_EMBEDDING_INDEX,
            "state": "ONLINE",
            "properties": ["local_embedding", "repo_name", "local_embedding_version"],
        },
    ]
