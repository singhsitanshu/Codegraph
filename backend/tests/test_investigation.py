"""Exercise multi-hop relations through the question tool and the stored graph."""

import asyncio
import json
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import pytest
from neo4j import Driver

from app.agent import code_queries, investigation
from app.agent.investigation import trace_callees
from app.database.driver import close_neo4j_driver
from app.graph.writer import delete_repository_graph
from app.handoff import mcp_server
from app.handoff.questions import HandoffError, HandoffQuestions
from app.ingestion.graph_ingestion import rebuild_repository_graph
from app.parsing.parser import CodeParser
from app.parsing.source_identity import identify_parsed_source


REPO = "owner/repository"
FILES = {
    "app/webhooks.py": "from app.sync import update\n\ndef handle_push():\n    update()\n",
    "app/sync.py": "from app.storage import write_graph\n\ndef update():\n    write_graph()\n",
    "app/storage.py": (
        "from app.notify import invalidate\n"
        "from tests.test_sync import check_write\n\n"
        "def write_graph():\n    invalidate()\n    check_write()\n    unknown_handler()\n"
    ),
    "app/notify.py": "def invalidate():\n    return 'private implementation line'\n",
    "app/decoy.py": "def update():\n    wrong_update()\n",
    "tests/test_sync.py": "def check_write():\n    return True\n\ndef update():\n    pass\n",
}


async def _store(repo_name: str) -> None:
    parser = CodeParser()
    parsed = [
        identify_parsed_source(
            await parser.parse_file(path, source.encode()), repository=repo_name, file_path=path
        )
        for path, source in FILES.items()
    ]
    ingestion = "app.ingestion.graph_ingestion"
    with (
        patch(f"{ingestion}.run_leiden_clustering", new=AsyncMock()),
        patch(f"{ingestion}.label_and_store_communities", new=AsyncMock()),
    ):
        await rebuild_repository_graph(parsed, repo_name, total_repo_tokens=1)


def test_ingested_flow_uses_exact_definitions_and_keeps_question_scope(
    live_neo4j: Driver, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo_name = f"integration/call-path-{uuid4().hex}"
    other_repo = f"{repo_name}-other"
    questions = HandoffQuestions()
    question, _ = questions.create(
        "codex", repo_name, "What happens after a push?", launch=lambda _: None, token="one"
    )
    other, _ = questions.create(
        "codex", other_repo, "What happens after a push?", launch=lambda _: None, token="two"
    )
    monkeypatch.setattr(mcp_server, "questions", questions)
    schema = mcp_server.TOOLS["relations"].input_schema
    assert "depth" in schema["properties"] and "depth" not in schema["required"]
    assert "repo_name" not in schema["properties"]

    async def relations(target: str, **arguments) -> str:
        return await mcp_server._run_tool(
            "relations", dict(question_id=question.id, kind="callees", target=target, **arguments)
        )

    async def scenario() -> None:
        agent = mcp_server._agent.set(question.agent)
        try:
            await _store(repo_name)
            # Even an edge corruptly linking two repositories cannot leave the question's repo.
            live_neo4j.execute_query(
                """
                MATCH (caller:Function {repo_name: $repo, name: 'update', file_path: 'app/sync.py'})
                SET caller.ambiguous_calls = ['ambiguous_overload']
                CREATE (target:Function {repo_name: $other, name: 'outside', file_path: 'other.py'})
                CREATE (caller)-[:CALLS]->(target)
                """,
                repo=repo_name, other=other_repo,
            )

            source_before = question.source.as_dict()
            flow = await relations("handle_push", depth=4)
            assert "untrusted repository data" in flow
            assert "[1] handle_push (app/webhooks.py:3:1)" in flow
            assert "[2] update (app/sync.py:3:1) (import, indexed call count 1)" in flow
            assert "Call path [1] -> [2]:" in flow
            assert "[3] write_graph (app/storage.py:4:1)" in flow
            assert "Call path [1] -> [2] -> [3]:" in flow
            assert "invalidate (app/notify.py:1:1)" in flow
            assert "unknown_handler (external or unresolved" in flow
            assert "Ambiguous calls left untraced: ambiguous_overload" in flow
            assert "check_write" not in flow
            assert "decoy.py" not in flow and "wrong_update" not in flow
            assert "outside" not in flow and "private implementation line" not in flow
            assert "Depth limit" not in flow
            assert question.source.as_dict() == source_before and question.calls == 1
            with pytest.raises(HandoffError):
                await mcp_server._run_tool(
                    "relations", dict(question_id=other.id, kind="callees", target="outside", depth=2)
                )
            assert other.calls == 0

            shallow = await relations("handle_push", depth=1)
            assert "Depth limit" in shallow and "write_graph" not in shallow
            scoped = await relations("handle_push", depth=4, include_tests=True)
            assert "Test files included" in scoped
            assert "check_write (tests/test_sync.py:1:1, test)" in scoped

            ambiguous = await relations("update", depth=2)
            assert "Ambiguous start" in ambiguous
            assert "app/decoy.py" in ambiguous and "app/sync.py" in ambiguous
            assert "tests/test_sync.py" not in ambiguous and "Call path" not in ambiguous
            selected = await relations("update", depth=2, path="app/sync.py", start_line=3)
            assert "[1] update (app/sync.py:3:1)" in selected and "write_graph" in selected
            wrong_column = await relations("update", depth=2, path="app/sync.py", start_column=2)
            assert "No indexed function definition matches" in wrong_column
            legacy = await relations("handle_push")
            assert "- update (app/sync.py)" in legacy and "Call path" not in legacy
            with pytest.raises(HandoffError, match="depth"):
                await relations("handle_push", depth=investigation.MAX_CALL_DEPTH + 1)
            assert question.source.as_dict() == source_before
        finally:
            mcp_server._agent.reset(agent)
            try:
                await delete_repository_graph(repo_name)
                await delete_repository_graph(other_repo)
            finally:
                await close_neo4j_driver()

    asyncio.run(scenario())


def _definition(key: str, **overrides) -> dict:
    return {
        "id": key, "name": key, "path": f"app/{key}.py", "line": 1, "column": 0,
        "resolution": "import", "count": 1, "external": False, "inferred": False,
    } | overrides


def _use_graph(monkeypatch: pytest.MonkeyPatch, calls: dict[str, list[dict]]) -> AsyncMock:
    async def fetch(repo_name, caller_ids, *, include_tests, test_paths, ambiguity_limit, call_limit):
        assert repo_name == REPO and not include_tests
        # Return the opposite row order to ensure the walk follows frontier order.
        return [
            {"id": caller_id, "calls": calls[caller_id][:call_limit], "ambiguous": []}
            for caller_id in reversed(caller_ids)
        ]

    frontier = AsyncMock(side_effect=fetch)
    monkeypatch.setattr(code_queries, "fetch_call_path_frontier", frontier)
    monkeypatch.setattr(code_queries, "fetch_call_path_roots", AsyncMock(return_value=[_definition("entry")]))
    return frontier


def test_cycles_and_shared_dependencies_have_distinct_evidence(monkeypatch: pytest.MonkeyPatch) -> None:
    frontier = _use_graph(
        monkeypatch,
        {
            "entry": [_definition("left"), _definition("right"), _definition("older", inferred=True)],
            "left": [_definition("shared"), _definition("right")],
            "right": [_definition("shared"), _definition("left")],
            "shared": [_definition("shared")],
        },
    )
    result = asyncio.run(trace_callees(REPO, "entry", depth=5))

    assert "cycle [3] -> [2] -> [3]" in result
    assert "cycle [4] -> [4]" in result
    assert "indexed call count 1, shared definition" in result
    assert "older (app/older.py:1:1) (file-scope inference, untraced)" in result
    assert [call.args[1] for call in frontier.await_args_list] == [
        ["entry"], ["left", "right"], ["shared"]
    ]


def test_fanout_and_total_limits_explain_dropped_paths(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(investigation, "MAX_FANOUT", 2)
    monkeypatch.setattr(investigation, "MAX_CALLS", 3)
    frontier = _use_graph(
        monkeypatch,
        {
            "entry": [_definition("first"), _definition("second"), _definition("fanout_hides")],
            "first": [_definition("next"), _definition("total_hides")],
            "second": [],
        },
    )
    result = asyncio.run(trace_callees(REPO, "entry", depth=6))

    assert "Fanout limit" in result and "Total call limit" in result
    assert "next (app/next.py:1:1)" in result
    assert "fanout_hides" not in result and "total_hides" not in result
    assert frontier.await_count == 2
    assert all(call.kwargs["call_limit"] == 3 for call in frontier.await_args_list)


def test_large_metadata_has_a_bounded_encoded_result(monkeypatch: pytest.MonkeyPatch) -> None:
    _use_graph(monkeypatch, {"entry": [_definition("extern", name="「" * 20_000, external=True)]})
    result = asyncio.run(trace_callees(REPO, "entry", depth=2))
    assert len(json.dumps(result)) <= investigation.MAX_RENDERED_SIZE
    assert result.endswith("Result size limit: additional evidence omitted.")
