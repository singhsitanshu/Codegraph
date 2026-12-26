"""Reading line ranges of stored files, and keeping their source elsewhere private."""

import asyncio
import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient

from app.graph.queries import FILE_SOURCE_QUERY, fetch_file_excerpt
from app.graph.view import fetch_graph_view
from app.main import app
from app.parsing.batch_parsing import parse_changed_files


REPO = "owner/repository"
SOURCE = "import os\n\nif os.name:\n    print('a\fb')\r\n"


def _driver(result):
    session = MagicMock(run=AsyncMock(return_value=result))
    context = MagicMock()
    context.__aenter__ = AsyncMock(return_value=session)
    context.__aexit__ = AsyncMock(return_value=None)
    return MagicMock(session=MagicMock(return_value=context)), session


def _read(record, start_line, end_line):
    driver, session = _driver(MagicMock(single=AsyncMock(return_value=record)))
    with patch("app.graph.queries.get_neo4j_driver", return_value=driver):
        excerpt = asyncio.run(fetch_file_excerpt("4:abc:7", REPO, start_line, end_line))
    session.run.assert_awaited_once_with(
        FILE_SOURCE_QUERY, node_id="4:abc:7", repo_name=REPO
    )
    return excerpt


@pytest.mark.parametrize(("lines", "code"), [
    ((1, 1), "import os"),
    ((2, 2), ""),
    ((3, 4), "if os.name:\n    print('a\fb')\r"),
])
def test_excerpt_is_the_exact_inclusive_range(lines, code):
    record = {"source_text": SOURCE, "file_path": "src/a.py"}
    assert _read(record, *lines) == {"code": code, "file_path": "src/a.py", "name": "a.py"}


@pytest.mark.parametrize("record", [
    None,
    {"source_text": None, "file_path": "src/a.py"},
    {"source_text": "one line", "file_path": "src/a.py"},
])
def test_unstored_lines_are_not_found(record):
    assert _read(record, 1, 2) is None


@pytest.mark.parametrize(("source", "line"), [("", 1), (SOURCE, 5), ("one\n\n", 3)])
def test_no_phantom_line_after_final_newline(source, line):
    assert _read({"source_text": source, "file_path": "a.py"}, line, line) is None


def _get(params, excerpt=None):
    fetch_excerpt = AsyncMock(return_value=excerpt)
    fetch_definition = AsyncMock()
    with (
        patch("app.graph.routes.fetch_file_excerpt", new=fetch_excerpt),
        patch("app.graph.routes.fetch_node_code", new=fetch_definition),
    ):
        response = TestClient(app).get(
            "/api/node/4%3Aabc%3A7/code", params={"repo_name": REPO, **params}
        )
    fetch_definition.assert_not_awaited()
    return response, fetch_excerpt


def test_code_endpoint_reads_a_file_range():
    excerpt = {"code": "x = 1", "file_path": "src/a.py", "name": "a.py"}
    response, fetch = _get({"start_line": 3, "end_line": 3}, excerpt)

    assert response.status_code == 200
    assert response.json() == excerpt
    fetch.assert_awaited_once_with("4:abc:7", REPO, 3, 3)


def test_code_endpoint_reports_a_missing_range():
    response, _ = _get({"start_line": 3, "end_line": 9})
    assert response.status_code == 404
    assert "lines" in response.json()["detail"]


@pytest.mark.parametrize("params", [
    {"start_line": 1},
    {"end_line": 1},
    {"start_line": 0, "end_line": 1},
    {"start_line": 3, "end_line": 2},
    {"start_line": "a", "end_line": 2},
])
def test_code_endpoint_rejects_an_invalid_range(params):
    response, fetch = _get(params)
    assert response.status_code == 422
    fetch.assert_not_awaited()


def test_full_ingest_parsing_keeps_the_whole_file(tmp_path):
    path = tmp_path / "a.py"
    path.write_bytes(SOURCE.encode() + b"# \xff\n")
    with patch("app.parsing.batch_parsing.count_tokens", return_value=1):
        batch = asyncio.run(parse_changed_files([str(path)]))
    assert [file.source_text for file in batch.files] == [SOURCE + "# \ufffd\n"]


def test_graph_payload_keeps_file_nodes_without_their_source():
    class Records:
        async def __aiter__(self):
            yield {
                "n_id": "4:abc:7",
                "n_labels": ["File"],
                "n_properties": {"path": "src/a.py", "source_text": SOURCE},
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

    driver, _ = _driver(Records())
    with patch("app.graph.queries.get_neo4j_driver", return_value=driver):
        graph = asyncio.run(fetch_graph_view(REPO))

    (node,) = graph["nodes"]
    assert (node["id"], node["labels"], node["file_path"]) == ("4:abc:7", ["File"], "src/a.py")
    assert "source_text" not in json.dumps(graph) and "import os" not in json.dumps(graph)
