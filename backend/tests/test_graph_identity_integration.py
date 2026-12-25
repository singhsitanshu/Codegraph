"""Disposable Neo4j verification; requires a working Docker daemon and image."""

import asyncio
import json
import shutil
import subprocess
import time
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import pytest
from neo4j import AsyncGraphDatabase, GraphDatabase

from app.database.driver import close_neo4j_driver
from app.graph import schema
from app.graph.queries import fetch_file_excerpt, fetch_node_code
from app.graph.view import fetch_graph_view
from app.graph.writer import (
    DELETE_FILES_QUERY,
    DELETE_ORPHAN_EXTERNAL_FUNCTIONS_QUERY,
    DELETE_OUTGOING_CALLS_QUERY,
    DELETE_STALE_FUNCTIONS_QUERY,
    DELETE_STALE_VARIABLES_QUERY,
    FETCH_EXISTING_DEFINITIONS_QUERY,
    FETCH_FILE_SYMBOLS_QUERY,
    MERGE_CALLS_QUERY,
    MERGE_EXTERNAL_CALLS_QUERY,
    MERGE_FILES_QUERY,
    MERGE_FUNCTIONS_QUERY,
    MERGE_VARIABLES_QUERY,
    delete_repository_graph,
)
from app.ingestion.graph_ingestion import apply_repository_changes, rebuild_repository_graph
from app.parsing.parser import CodeParser
from app.parsing.source_identity import identify_parsed_source


REPO = "integration/identity"
PASSWORD = "integration-password"
IMAGE = "neo4j:2026.07.1"


@pytest.fixture(scope="module")
def disposable_neo4j():
    if shutil.which("docker") is None:
        pytest.skip("Docker CLI is unavailable; disposable Neo4j not started")
    daemon = subprocess.run(["docker", "info", "--format", "{{.ServerVersion}}"], capture_output=True, text=True)
    if daemon.returncode:
        pytest.skip("Docker daemon is unavailable; disposable Neo4j not started")
    name = f"codegraph-identity-test-{uuid4().hex[:12]}"
    started = subprocess.run(
        ["docker", "run", "--rm", "-d", "--name", name,
         "-e", f"NEO4J_AUTH=neo4j/{PASSWORD}", "-p", "127.0.0.1::7687", IMAGE],
        capture_output=True, text=True, timeout=180,
    )
    if started.returncode:
        pytest.fail(f"Unable to start disposable Neo4j: {started.stderr.strip()}")
    try:
        port_result = subprocess.run(["docker", "port", name, "7687/tcp"], capture_output=True, text=True, check=True)
        port = port_result.stdout.strip().rsplit(":", 1)[-1]
        uri = f"bolt://127.0.0.1:{port}"
        driver = GraphDatabase.driver(uri, auth=("neo4j", PASSWORD), connection_timeout=2)
        for _ in range(60):
            try:
                driver.verify_connectivity()
                break
            except Exception:
                time.sleep(1)
        else:
            pytest.fail("Disposable Neo4j did not become ready within 60 seconds")
        try:
            with driver.session() as session:
                # The application's real schema, so plans reflect production.
                for query in schema.DATABASE_INDEX_QUERIES:
                    session.run(query).consume()
                session.run("CALL db.awaitIndexes(60)").consume()
            yield uri, driver
        finally:
            driver.close()
    finally:
        subprocess.run(["docker", "rm", "-f", name], capture_output=True, timeout=30)


async def _fake_embeddings(texts):
    return [[0.1, 0.2, 0.3] for _ in texts]


WRITE_QUERIES = [
    FETCH_EXISTING_DEFINITIONS_QUERY,
    FETCH_FILE_SYMBOLS_QUERY,
    DELETE_FILES_QUERY,
    DELETE_STALE_FUNCTIONS_QUERY,
    DELETE_STALE_VARIABLES_QUERY,
    DELETE_OUTGOING_CALLS_QUERY,
    DELETE_ORPHAN_EXTERNAL_FUNCTIONS_QUERY,
    MERGE_FILES_QUERY,
    MERGE_FUNCTIONS_QUERY,
    MERGE_VARIABLES_QUERY,
    MERGE_CALLS_QUERY,
    MERGE_EXTERNAL_CALLS_QUERY,
]


@pytest.mark.parametrize("query", WRITE_QUERIES)
def test_write_plans_avoid_database_wide_scans(disposable_neo4j, query):
    _, driver = disposable_neo4j
    with driver.session() as session:
        plan = session.run(
            "EXPLAIN " + query, repo_name=REPO, paths=["src/test.py"],
            entity_ids=["fn:test"],
            batch=[{
                "caller_id": "fn:test", "target_id": "fn:other", "entity_id": "fn:test",
                "target_name": "remote", "file_path": "src/test.py", "path": "src/test.py",
            }],
        ).consume().plan

    def operators(node):
        yield node["operatorType"]
        for child in node.get("children", []):
            yield from operators(child)

    types = list(operators(plan))
    assert not any(operator.startswith("AllNodesScan") for operator in types)
    if query.lstrip().startswith("UNWIND"):
        assert any("IndexSeek" in operator for operator in types)


def test_persisted_identity_calls_source_and_refresh(disposable_neo4j):
    uri, sync_driver = disposable_neo4j

    async def run():
        async_driver = AsyncGraphDatabase.driver(uri, auth=("neo4j", PASSWORD))
        parser = CodeParser()
        async def parse(path, code):
            return identify_parsed_source(
                await parser.parse_file(path, code), repository=REPO, file_path=path
            )
        auth = await parse("src/auth.py", b"def validate():\n return 'auth'\ndef caller():\n validate()\n remote()\noutside()\n")
        payments = await parse("src/payments.py", b"def validate():\n return 'payments'\n")
        try:
            with (
                patch("app.graph.writer.get_neo4j_driver", return_value=async_driver),
                patch("app.graph.queries.get_neo4j_driver", return_value=async_driver),
                patch("app.ingestion.graph_ingestion.generate_embeddings", side_effect=_fake_embeddings),
                patch("app.ingestion.graph_ingestion.run_leiden_clustering", new=AsyncMock()),
                patch("app.ingestion.graph_ingestion.label_and_store_communities", new=AsyncMock()),
            ):
                await rebuild_repository_graph([auth, payments], REPO, total_repo_tokens=1)
                graph = await fetch_graph_view(REPO)
                validates = [n for n in graph["nodes"] if n["data"].get("name") == "validate"]
                assert len(validates) == 2
                assert len({n["data"]["entity_id"] for n in validates}) == 2
                codes = [await fetch_node_code(n["id"], REPO) for n in validates]
                assert {c["file_path"] for c in codes} == {"src/auth.py", "src/payments.py"}
                assert {c["file_path"]: c["code"] for c in codes} == {
                    "src/auth.py": "def validate():\n return 'auth'",
                    "src/payments.py": "def validate():\n return 'payments'",
                }
                # caller -> validate (same file) and caller -> remote (external);
                # the file-scope outside() call has no caller and is not stored.
                assert len([e for e in graph["edges"] if e["label"] == "CALLS"]) == 2
                externals = [n for n in graph["nodes"] if n["data"].get("external")]
                assert [n["data"]["name"] for n in externals] == ["remote"]
                assert "Function" not in externals[0]["labels"]

                await rebuild_repository_graph([auth, payments], REPO, total_repo_tokens=1)
                with sync_driver.session() as session:
                    record = session.run("MATCH (f:Function {repo_name: $repo}) RETURN count(f) AS n, count(DISTINCT f.entity_id) AS distinct_ids", repo=REPO).single()
                    assert (record["n"], record["distinct_ids"]) == (3, 3)
                    defines = session.run("MATCH (file:File {repo_name: $repo})-[:DEFINES]->(f:Function) RETURN file.path AS path, f.file_path AS stored", repo=REPO).data()
                    assert len(defines) == 3 and all(row["path"] == row["stored"] for row in defines)
                    assert session.run("MATCH (:Function {repo_name: $repo})-[r:CALLS]->(:Function) RETURN count(r) AS n", repo=REPO).single()["n"] == 1
                    assert session.run("MATCH (e:ExternalFunction {repo_name: $repo}) RETURN count(e) AS n", repo=REPO).single()["n"] == 1

                changed = await parse("src/auth.py", b"def validate():\n return 'auth-v2'\ndef added(): pass\n")
                await apply_repository_changes([changed], REPO, deleted_file_paths=["src/payments.py"])
                with sync_driver.session() as session:
                    names = session.run("MATCH (f:Function {repo_name: $repo}) RETURN collect(f.name) AS names", repo=REPO).single()["names"]
                    assert set(names) == {"validate", "added"}
                    assert session.run("MATCH (f:Function {repo_name: $repo})-[r:CALLS]->() RETURN count(r) AS n", repo=REPO).single()["n"] == 0
                    assert session.run("MATCH (e:ExternalFunction {repo_name: $repo}) RETURN count(e) AS n", repo=REPO).single()["n"] == 0

                await rebuild_repository_graph([payments], REPO, total_repo_tokens=1)
                with sync_driver.session() as session:
                    assert session.run("MATCH (f:Function {repo_name: $repo}) RETURN collect(f.file_path) AS paths", repo=REPO).single()["paths"] == ["src/payments.py"]
        finally:
            await async_driver.close()

    asyncio.run(run())


def test_incremental_update_resolves_calls_like_a_full_rebuild(disposable_neo4j):
    uri, sync_driver = disposable_neo4j
    unchanged = {
        "pkg/__init__.py": b"from .impl import make as build\n",
        "pkg/impl.py": (
            b"from .base import Base\n"
            b"class Client(Base):\n"
            b"    def send(self): pass\n"
            b"def make() -> Client:\n"
            b"    return Client()\n"
        ),
        "pkg/base.py": b"class Base:\n    def close(self): pass\n",
    }
    changed = b"""from pkg import build
def use(session):
    client = build()
    client.send()
    client.close()
    session.close()
"""

    def stored_calls():
        with sync_driver.session() as session:
            return session.run(
                "MATCH (a:Function {repo_name: $repo})-[r:CALLS]->(b) "
                "RETURN a.qualified_name AS caller, coalesce(b.qualified_name, b.name) AS target, "
                "b:Function AS internal, r.resolution AS resolution, r.call_count AS count "
                "ORDER BY caller, target, internal",
                repo=REPO,
            ).data()

    async def run():
        async_driver = AsyncGraphDatabase.driver(uri, auth=("neo4j", PASSWORD))
        parser = CodeParser()

        async def parse(path, code):
            return identify_parsed_source(
                await parser.parse_file(path, code), repository=REPO, file_path=path
            )

        others = [await parse(path, code) for path, code in unchanged.items()]
        before = await parse("app.py", b"def use(): pass\n")
        after = await parse("app.py", changed)
        try:
            with (
                patch("app.graph.writer.get_neo4j_driver", return_value=async_driver),
                patch("app.graph.queries.get_neo4j_driver", return_value=async_driver),
                patch("app.ingestion.graph_ingestion.generate_embeddings", side_effect=_fake_embeddings),
                patch("app.ingestion.graph_ingestion.run_leiden_clustering", new=AsyncMock()),
                patch("app.ingestion.graph_ingestion.label_and_store_communities", new=AsyncMock()),
            ):
                await rebuild_repository_graph([*others, after], REPO, total_repo_tokens=1)
                full = stored_calls()
                await rebuild_repository_graph([*others, before], REPO, total_repo_tokens=1)
                await apply_repository_changes([after], REPO, deleted_file_paths=[])
                assert stored_calls() == full
                assert [(row["target"], row["internal"], row["resolution"]) for row in full if row["caller"] == "use"] == [
                    ("Base.close", True, "receiver_type"),
                    ("Client.send", True, "receiver_type"),
                    ("close", False, "external"),
                    ("make", True, "import"),
                ]
                assert '"symbols"' not in json.dumps(await fetch_graph_view(REPO))

                # A graph written before symbols were stored links nothing by name.
                with sync_driver.session() as session:
                    session.run("MATCH (f:File {repo_name: $repo}) REMOVE f.symbols", repo=REPO).consume()
                await apply_repository_changes([after], REPO, deleted_file_paths=[])
                assert not any(row["internal"] for row in stored_calls())
        finally:
            await async_driver.close()

    asyncio.run(run())


def test_file_excerpts_follow_updates_and_stay_scoped(live_neo4j):
    repo = f"integration/excerpts-{uuid4().hex}"
    parser = CodeParser()

    async def parse(path, code):
        return identify_parsed_source(
            await parser.parse_file(path, code), repository=repo, file_path=path
        )

    def file_ids():
        with live_neo4j.session() as session:
            rows = session.run(
                "MATCH (f:File {repo_name: $repo}) RETURN f.path AS path, elementId(f) AS id",
                repo=repo,
            ).data()
        return {row["path"]: row["id"] for row in rows}

    async def run():
        first = await parse("src/a.py", b"import os\n\nif os.name:\n    print('v1')\n")
        deleted = await parse("src/b.py", b"B = 1\n")
        try:
            with (
                patch("app.ingestion.graph_ingestion.run_leiden_clustering", new=AsyncMock()),
                patch("app.ingestion.graph_ingestion.label_and_store_communities", new=AsyncMock()),
            ):
                await rebuild_repository_graph([first, deleted], repo, total_repo_tokens=1)
                ids = file_ids()
                node_id = ids["src/a.py"]
                assert await fetch_file_excerpt(node_id, repo, 3, 4) == {
                    "code": "if os.name:\n    print('v1')",
                    "file_path": "src/a.py",
                    "name": "a.py",
                }
                assert await fetch_file_excerpt(node_id, REPO, 3, 4) is None
                assert await fetch_node_code(node_id, repo) is None

                graph = await fetch_graph_view(repo)
                assert {node["id"] for node in graph["nodes"]} == set(ids.values())
                assert "source_text" not in json.dumps(graph)
                assert "print(" not in json.dumps(graph)

                changed = await parse("src/a.py", b"print('v2')\n")
                await apply_repository_changes([changed], repo, deleted_file_paths=["src/b.py"])
                assert file_ids() == {"src/a.py": node_id}
                excerpt = await fetch_file_excerpt(node_id, repo, 1, 1)
                assert excerpt["code"] == "print('v2')"
                assert await fetch_file_excerpt(node_id, repo, 3, 4) is None
                assert await fetch_file_excerpt(ids["src/b.py"], repo, 1, 1) is None
        finally:
            try:
                await delete_repository_graph(repo)
            finally:
                await close_neo4j_driver()

    asyncio.run(run())


def test_variable_source_survives_edits_and_expires_on_deletion(live_neo4j):
    repo = f"integration/variables-{uuid4().hex}"
    parser = CodeParser()

    async def parse(path, code):
        return identify_parsed_source(
            await parser.parse_file(path, code), repository=repo, file_path=path
        )

    def stored():
        with live_neo4j.session() as session:
            rows = session.run(
                "MATCH (v:Variable {repo_name: $repo}) "
                "RETURN v.qualified_name AS name, elementId(v) AS id, "
                "EXISTS { (:File {repo_name: $repo})-[:DECLARES]->(v) } AS linked",
                repo=repo,
            ).data()
        assert all(row["linked"] for row in rows)
        return {row["name"]: row["id"] for row in rows}

    async def run():
        config = await parse("cfg.py", b"OLD = 3\nclass C:\n    salt = 1\n")
        deleted = await parse("deleted.py", b"OTHER = 2\n")
        try:
            with (
                patch("app.ingestion.graph_ingestion.run_leiden_clustering", new=AsyncMock()),
                patch("app.ingestion.graph_ingestion.label_and_store_communities", new=AsyncMock()),
            ):
                await rebuild_repository_graph([config, deleted], repo, total_repo_tokens=20)
                ids = stored()
                assert set(ids) == {"OLD", "C.salt", "OTHER"}
                graph = await fetch_graph_view(repo)
                assert all("Variable" not in node["labels"] for node in graph["nodes"])
                node_id = ids["C.salt"]
                assert await fetch_node_code(node_id, REPO) is None
                changed = await parse("cfg.py", b"class C:\n    salt = 4\n")
                await apply_repository_changes([changed], repo, deleted_file_paths=["deleted.py"])
                assert stored() == {"C.salt": node_id}
                assert await fetch_node_code(node_id, repo) == {
                    "name": "salt", "code": "salt = 4", "file_path": "cfg.py"
                }
        finally:
            try:
                await delete_repository_graph(repo)
            finally:
                await close_neo4j_driver()
        assert stored() == {}

    asyncio.run(run())
