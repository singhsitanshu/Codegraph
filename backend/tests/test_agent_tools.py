"""Unit tests for the repository-scoped LangGraph traversal tools."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from pydantic import ValidationError

from app.agent.code_queries import (
    ARCHITECTURAL_SUBSYSTEMS_QUERY,
    CALLERS_QUERY,
    CODEBASE_STRUCTURE_QUERY,
    EXTERNAL_DEPENDENCIES_QUERY,
    FUNCTIONS_IN_FILE_QUERY,
    OUTGOING_DEPENDENCIES_QUERY,
    SEMANTIC_CODE_SEARCH_QUERY,
)
from app.agent.graph import (
    ARCHITECTURE_TOOL_NAME,
    CODE_AGENT_SYSTEM_PROMPT,
    FIND_FUNCTIONS_TOOL_NAME,
    READ_FUNCTIONS_TOOL_NAME,
    ask_code_agent,
    build_repository_tools,
)
from app.agent.source_reading import SourceReading
from app.embeddings.constants import FUNCTION_EMBEDDING_INDEX


REPO = "owner/repository"
TOOLS = {
    graph_tool.name: graph_tool
    for graph_tool in build_repository_tools(REPO, SourceReading())
}


def test_code_agent_system_prompt_requires_structured_markdown() -> None:
    rendered_prompt = CODE_AGENT_SYSTEM_PROMPT.format(repo_name=REPO)

    assert "expert Senior Staff Engineer" in rendered_prompt
    assert "Never output large walls of text" in rendered_prompt
    assert "Markdown headings (`##`)" in rendered_prompt
    assert "bullet points or numbered lists" in rendered_prompt
    assert "`api.py`" in rendered_prompt
    assert "```python" in rendered_prompt
    assert "owner/repository" in rendered_prompt
    assert f"`{ARCHITECTURE_TOOL_NAME}` tool" in rendered_prompt
    assert ARCHITECTURE_TOOL_NAME in TOOLS
    assert "labeled architectural" in rendered_prompt
    assert "function count" in rendered_prompt
    for tool_name in (FIND_FUNCTIONS_TOOL_NAME, READ_FUNCTIONS_TOOL_NAME):
        assert f"`{tool_name}`" in rendered_prompt
        assert tool_name in TOOLS
    assert "tokens" not in rendered_prompt
    assert "Only the code of functions can be read" in rendered_prompt
    assert "functions of each relevant part before answering" in rendered_prompt
    assert "never recall or reconstruct it" in rendered_prompt
    assert "never decline" in rendered_prompt
    assert "unless a tool returned it" in rendered_prompt


def _invoke_tool(tool, arguments, records):
    result = MagicMock()
    result.data = AsyncMock(return_value=records)
    session = MagicMock()
    session.run = AsyncMock(return_value=result)
    session_context = MagicMock()
    session_context.__aenter__ = AsyncMock(return_value=session)
    session_context.__aexit__ = AsyncMock(return_value=None)
    driver = MagicMock()
    driver.session.return_value = session_context

    with patch("app.agent.code_queries.get_neo4j_driver", return_value=driver):
        output = asyncio.run(tool.ainvoke(arguments))
    return output, session.run


def test_list_codebase_structure_returns_newline_separated_paths() -> None:
    output, run_query = _invoke_tool(
        TOOLS["list_codebase_structure"],
        {},
        [
            {"file_path": "src/a.py"},
            {"file_path": "src/b.py"},
        ],
    )

    assert output == "src/a.py\nsrc/b.py"
    run_query.assert_awaited_once_with(
        CODEBASE_STRUCTURE_QUERY,
        repo_name="owner/repository",
    )


def test_list_functions_in_file_formats_function_names() -> None:
    output, run_query = _invoke_tool(
        TOOLS["list_functions_in_file"],
        {
            "file_path": " src/client.py ",
        },
        [
            {"function_name": "build_request", "start_line": 4},
            {"function_name": "send_request", "start_line": 19},
        ],
    )

    assert output == (
        "Functions in src/client.py:\n"
        "- build_request (line 4)\n"
        "- send_request (line 19)"
    )
    run_query.assert_awaited_once_with(
        FUNCTIONS_IN_FILE_QUERY,
        repo_name="owner/repository",
        file_path="src/client.py",
    )


def test_query_outgoing_dependencies_formats_targets_and_locations() -> None:
    output, run_query = _invoke_tool(
        TOOLS["query_outgoing_dependencies"],
        {
            "function_name": " send ",
        },
        [
            {
                "target_name": "prepare",
                "target_file": "src/client.py",
                "is_external": False,
            },
            {
                "target_name": "http_call",
                "target_file": None,
                "is_external": True,
            },
        ],
    )

    assert output == (
        "Outgoing dependencies for send:\n"
        "- prepare (src/client.py)\n"
        "- http_call (External/Built-in)"
    )
    run_query.assert_awaited_once_with(
        OUTGOING_DEPENDENCIES_QUERY,
        repo_name="owner/repository",
        func_name="send",
    )


def test_query_outgoing_dependencies_separates_same_named_definitions() -> None:
    output, _ = _invoke_tool(
        TOOLS["query_outgoing_dependencies"],
        {"function_name": "run"},
        [
            {
                "caller_name": "Alpha.run",
                "caller_file": "src/a.py",
                "target_name": "prepare",
                "target_file": "src/a.py",
                "is_external": False,
            },
            {
                "caller_name": "Beta.run",
                "caller_file": "src/b.py",
                "target_name": "print",
                "target_file": None,
                "is_external": True,
            },
        ],
    )

    assert output == (
        "Outgoing dependencies for 2 definitions named run:\n"
        "Alpha.run (src/a.py):\n"
        "  - prepare (src/a.py)\n"
        "Beta.run (src/b.py):\n"
        "  - print (External/Built-in)"
    )


def test_blast_radius_surfaces_external_target_status() -> None:
    output, run_query = _invoke_tool(
        TOOLS["query_graph_blast_radius"],
        {
            "function_name": "Exception",
        },
        [
            {
                "caller": "validate",
                "file_paths": ["src/validation.py"],
                "target_is_external": True,
            }
        ],
    )

    payload = json.loads(output)
    assert payload["target_is_external"] is True
    assert payload["callers"][0]["target_is_external"] is True
    run_query.assert_any_await(
        CALLERS_QUERY,
        repo_name="owner/repository",
        func_name="Exception",
    )


def test_list_external_dependencies_formats_repository_boundary() -> None:
    output, run_query = _invoke_tool(
        TOOLS["list_external_dependencies"],
        {},
        [
            {"function_name": "Exception"},
            {"function_name": "requests_get"},
        ],
    )

    assert output == (
        "External dependencies:\n"
        "- Exception\n"
        "- requests_get"
    )
    run_query.assert_awaited_once_with(
        EXTERNAL_DEPENDENCIES_QUERY,
        repo_name="owner/repository",
    )


def test_semantic_code_search_embeds_and_formats_scoped_matches() -> None:
    embedding = [0.1, 0.2, 0.3]
    result = MagicMock()
    result.data = AsyncMock(
        return_value=[
            {
                "function_name": "process_payment",
                "file_path": "src/payments.py",
                "score": 0.91234,
            }
        ]
    )
    session = MagicMock()
    session.run = AsyncMock(return_value=result)
    session_context = MagicMock()
    session_context.__aenter__ = AsyncMock(return_value=session)
    session_context.__aexit__ = AsyncMock(return_value=None)
    driver = MagicMock()
    driver.session.return_value = session_context
    embed_query = AsyncMock(return_value=embedding)

    with (
        patch("app.agent.code_queries.get_neo4j_driver", return_value=driver),
        patch("app.agent.graph.generate_embedding", new=embed_query),
    ):
        output = asyncio.run(
            TOOLS["semantic_code_search"].ainvoke(
                {
                    "query": "take a customer payment",
                            "top_k": 5,
                }
            )
        )

    assert output == (
        'Semantic code matches for "take a customer payment":\n'
        "- process_payment (src/payments.py) — similarity 0.9123"
    )
    embed_query.assert_awaited_once_with("take a customer payment")
    session.run.assert_awaited_once_with(
        SEMANTIC_CODE_SEARCH_QUERY,
        query_vector=embedding,
        repo_name="owner/repository",
        top_k=5,
    )
    assert "SEARCH node IN" in SEMANTIC_CODE_SEARCH_QUERY
    assert (
        f"VECTOR INDEX {FUNCTION_EMBEDDING_INDEX}" in SEMANTIC_CODE_SEARCH_QUERY
    )
    assert "SCORE AS score" in SEMANTIC_CODE_SEARCH_QUERY
    assert "db.index.vector.queryNodes" not in SEMANTIC_CODE_SEARCH_QUERY


def test_analyze_architectural_subsystems_returns_scoped_communities() -> None:
    records = [
        {
            "id": 4,
            "module_title": "Database Transactions",
            "module_description": "Coordinates database transaction state.",
            "function_count": 12,
        }
    ]
    output, run_query = _invoke_tool(
        TOOLS["analyze_architectural_subsystems"],
        {},
        records,
    )

    summaries, _, note = output.partition("\n")
    assert json.loads(summaries) == records
    assert "not evidence" in note
    assert "Open functions before explaining behaviour" in note
    run_query.assert_awaited_once_with(
        ARCHITECTURAL_SUBSYSTEMS_QUERY,
        repo_name="owner/repository",
    )


@pytest.mark.parametrize(
    ("tool_name", "arguments"),
    [
        ("query_graph_blast_radius", {"function_name": "  "}),
        ("list_functions_in_file", {"file_path": ""}),
        ("query_outgoing_dependencies", {"function_name": " "}),
        ("semantic_code_search", {"query": "  "}),
        ("semantic_code_search", {"query": "payments", "top_k": 0}),
        ("semantic_code_search", {"query": "payments", "top_k": 21}),
        ("find_functions_by_name", {"name": " "}),
        ("read_functions", {"functions": []}),
    ],
)
def test_tools_reject_invalid_llm_arguments_before_querying(
    tool_name, arguments
) -> None:
    driver = MagicMock()
    with (
        patch("app.agent.code_queries.get_neo4j_driver", return_value=driver),
        pytest.raises(ValidationError),
    ):
        asyncio.run(TOOLS[tool_name].ainvoke(arguments))
    driver.session.assert_not_called()


def test_code_agent_runs_with_tools_bound_to_the_requested_repository() -> None:
    compiled_agent = MagicMock()
    compiled_agent.ainvoke = AsyncMock(
        return_value={"messages": [SimpleNamespace(content="Answer")]}
    )

    with (
        patch("app.agent.graph._get_code_model", return_value=MagicMock()),
        patch(
            "app.agent.graph.create_react_agent",
            return_value=compiled_agent,
        ) as create_agent,
    ):
        result = asyncio.run(ask_code_agent("Explain it", REPO))

    assert result.answer == "Answer"
    registered_tools = create_agent.call_args.kwargs["tools"]
    assert [registered_tool.name for registered_tool in registered_tools] == [
        "query_graph_blast_radius",
        "list_codebase_structure",
        "list_functions_in_file",
        "query_outgoing_dependencies",
        "list_external_dependencies",
        "semantic_code_search",
        "analyze_architectural_subsystems",
        "find_functions_by_name",
        "read_functions",
    ]
    output, run_query = _invoke_tool(
        registered_tools[1],
        {},
        [{"file_path": "src/a.py"}],
    )
    assert output == "src/a.py"
    run_query.assert_awaited_once_with(
        CODEBASE_STRUCTURE_QUERY,
        repo_name=REPO,
    )


@pytest.mark.parametrize("graph_tool", TOOLS.values(), ids=TOOLS.keys())
def test_model_cannot_choose_the_repository_scope(graph_tool) -> None:
    assert "repo_name" not in graph_tool.tool_call_schema.model_json_schema()[
        "properties"
    ]


def test_model_supplied_repository_name_is_ignored() -> None:
    _, run_query = _invoke_tool(
        TOOLS["list_external_dependencies"],
        {"repo_name": "attacker/other-repository"},
        [],
    )

    run_query.assert_awaited_once_with(
        EXTERNAL_DEPENDENCIES_QUERY,
        repo_name=REPO,
    )
