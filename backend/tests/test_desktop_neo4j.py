"""The macOS app's private Neo4j, run from the staged files.

The live tests need ``desktop/prepare-neo4j.sh`` to have run and
``CODEGRAPH_TEST_RESOURCES`` to name the staged ``resources`` folder. They keep
all data in pytest's temporary folder.
"""

import os
import signal
import socket
import stat
import subprocess
from pathlib import Path

import pytest
from neo4j import GraphDatabase
from neo4j.exceptions import AuthError

import desktop_neo4j
from desktop_neo4j import Neo4jError


RESOURCES = os.environ.get("CODEGRAPH_TEST_RESOURCES")
live = pytest.mark.skipif(not RESOURCES, reason="CODEGRAPH_TEST_RESOURCES is not set")


def _query(server: desktop_neo4j.Neo4jServer, query: str) -> list[dict]:
    with GraphDatabase.driver(server.uri, auth=(server.user, server.password)) as driver:
        return [record.data() for record in driver.execute_query(query).records]


def _sockets(pid: int) -> list[str]:
    """Return every network socket of a process, whether TCP or UDP."""

    result = subprocess.run(
        ["/usr/sbin/lsof", "-nP", "-a", "-p", str(pid), "-i", "-Fn"],
        capture_output=True,
        text=True,
    )
    return [line[1:] for line in result.stdout.splitlines() if line.startswith("n")]


def test_missing_program_is_reported(tmp_path: Path) -> None:
    with pytest.raises(Neo4jError, match="missing"):
        desktop_neo4j.start(tmp_path / "resources", tmp_path / "data")

    assert not (tmp_path / "data").exists()


def test_an_unrelated_process_is_not_stopped(tmp_path: Path) -> None:
    paths = desktop_neo4j._Paths(tmp_path, tmp_path / "neo4j")
    paths.create()
    with subprocess.Popen(["/bin/sleep", "60"]) as other:
        paths.pid.write_text(str(other.pid))
        desktop_neo4j._stop_abandoned(paths)
        assert other.poll() is None
        other.kill()
    assert not paths.pid.exists()


@live
def test_server_is_private_and_keeps_its_data(tmp_path: Path) -> None:
    # A space, as in the real "Application Support".
    data = tmp_path / "Application Support" / "v1"
    first = desktop_neo4j.start(Path(RESOURCES), data)
    try:
        # Only the listener itself. Connections closed by the readiness check may linger.
        address = first.uri.removeprefix("bolt://")
        assert {name.split("->")[0] for name in _sockets(first.process.pid)} == {address}
        assert first.uri.startswith("bolt://127.0.0.1:")
        assert first.password not in repr(first)
        command = subprocess.run(
            ["/bin/ps", "-ww", "-o", "command=", "-p", str(first.process.pid)],
            capture_output=True,
            text=True,
        ).stdout
        assert first.password not in command
        with (
            pytest.raises(AuthError),
            GraphDatabase.driver(first.uri, auth=("neo4j", "neo4j")) as driver,
        ):
            driver.verify_connectivity()
        with pytest.raises(Neo4jError, match="already running"):
            desktop_neo4j.start(Path(RESOURCES), data)

        _query(first, "CREATE (:F {id: 1})-[:CALLS]->(:F {id: 2})-[:CALLS]->(:F {id: 3})")
        _query(
            first,
            "CREATE VECTOR INDEX v FOR (f:F) ON f.embedding OPTIONS {indexConfig: "
            "{`vector.dimensions`: 1024, `vector.similarity_function`: 'cosine'}}",
        )
        _query(
            first,
            "MATCH (f:F) SET f.embedding = [i IN range(1, 1024) | toFloat(i % (f.id + 1)) + 1]",
        )
        _query(first, "CALL db.awaitIndexes(60)")
        # The same kind of projection and algorithm that finds the communities.
        _query(
            first,
            "CALL gds.graph.project('g', 'F', {CALLS: {orientation: 'UNDIRECTED'}}) "
            "YIELD nodeCount RETURN nodeCount",
        )
        [leiden] = _query(
            first,
            "CALL gds.leiden.write('g', {writeProperty: 'community'}) "
            "YIELD nodePropertiesWritten RETURN nodePropertiesWritten",
        )
        assert leiden == {"nodePropertiesWritten": 3}
    finally:
        first.stop()
    first.stop()
    assert first.process.returncode is not None

    second = desktop_neo4j.start(Path(RESOURCES), data)
    try:
        assert second.password == first.password
        assert _query(second, "MATCH (f:F) RETURN count(f.community) AS n") == [{"n": 3}]
        nearest = _query(
            second,
            "MATCH (f:F {id: 2}) CALL db.index.vector.queryNodes('v', 1, f.embedding) "
            "YIELD node RETURN node.id AS id",
        )
        assert nearest == [{"id": 2}]
    finally:
        second.stop()

    root = data / "neo4j"
    assert stat.S_IMODE(root.stat().st_mode) == 0o700
    assert stat.S_IMODE((root / "password").stat().st_mode) == 0o600
    assert not list((root / "tmp").glob("initial-password*"))
    leaks = [
        path
        for path in root.rglob("*")
        if path.is_file()
        and path.name != "password"
        and first.password.encode() in path.read_bytes()
    ]
    assert leaks == []


@live
def test_a_taken_port_is_replaced(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    free_address = desktop_neo4j._free_address
    with socket.create_server(("127.0.0.1", 0)) as other:
        taken = f"127.0.0.1:{other.getsockname()[1]}"
        addresses = [taken]
        monkeypatch.setattr(
            desktop_neo4j, "_free_address", lambda: addresses.pop() if addresses else free_address()
        )
        server = desktop_neo4j.start(Path(RESOURCES), tmp_path)
        try:
            assert server.uri != f"bolt://{taken}"
            assert _query(server, "RETURN 1 AS n") == [{"n": 1}]
        finally:
            server.stop()


@live
def test_server_left_by_a_killed_app_is_replaced(tmp_path: Path) -> None:
    abandoned = desktop_neo4j.start(Path(RESOURCES), tmp_path)
    # A killed app loses its lock but leaves the server running.
    abandoned._lock.close()
    replacement = desktop_neo4j.start(Path(RESOURCES), tmp_path)
    try:
        assert abandoned.process.wait(5) in (0, 128 + signal.SIGTERM, -signal.SIGTERM)
        assert _query(replacement, "RETURN 1 AS n") == [{"n": 1}]
    finally:
        replacement.stop()
