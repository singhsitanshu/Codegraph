"""Tests for the structure questions the ``relations`` tool answers."""

import asyncio
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

from app.agent.relations import describe_relations


REPO = "owner/repository"


def _describe(kind: str, target: str | None = None, **results: list[dict[str, Any]]) -> str:
    """Answer from the given result of each ``code_queries`` function."""

    fetches = {name: AsyncMock(return_value=rows) for name, rows in results.items()}
    with patch.multiple("app.agent.code_queries", **fetches):
        output = asyncio.run(describe_relations(REPO, kind, target))
    for fetch in fetches.values():
        fetch.assert_awaited_once()
        assert fetch.await_args.args[0] == REPO
    return output


def _caller(name: str, target: str = "Session.send", **overrides: Any) -> dict[str, Any]:
    return {
        "caller": name,
        "file_paths": ["src/a.py"],
        "target": target,
        "target_file": "src/s.py",
        "target_is_external": False,
    } | overrides


def test_callers_are_grouped_by_definition_and_separate_from_possible_ones() -> None:
    output = _describe(
        "callers",
        "send",
        fetch_callers=[
            _caller("get"),
            _caller("post", file_paths=["src/a.py", "src/b.py"]),
            _caller("mail", "send", target_file=None, target_is_external=True),
        ],
        fetch_possible_callers=[
            {"caller": "guess", "file_path": "src/c.py", "start_line": 7}
        ],
    )

    assert output == (
        "Callers of Session.send (src/s.py):\n"
        "- get (src/a.py)\n"
        "- post (src/a.py, src/b.py)\n"
        "Callers of send (external):\n"
        "- mail (src/a.py)\n"
        "Possible callers, unconfirmed (calls to this name that match no single definition):\n"
        "- guess (src/c.py:7)"
    )


def test_possible_callers_are_found_by_simple_name_and_bounded() -> None:
    possible = AsyncMock(
        return_value=[
            {"caller": f"caller_{index}", "file_path": "a.py", "start_line": index}
            for index in range(21)
        ]
    )
    with patch("app.agent.code_queries.fetch_possible_callers", new=possible):
        output = _describe("callers", "Session.send", fetch_callers=[])

    possible.assert_awaited_once_with(REPO, "send", limit=21)
    assert output.startswith("No confirmed callers of Session.send are stored.\nPossible callers")
    assert "caller_19" in output and "caller_20" not in output
    assert output.endswith("Only the first 20 are shown; more exist.")


def test_callers_say_when_the_query_limit_was_reached() -> None:
    output = _describe(
        "callers",
        "send",
        fetch_callers=[_caller(f"caller_{index}") for index in range(100)],
        fetch_possible_callers=[],
    )

    assert output.endswith("Only the first 100 are shown; more may exist.")


def test_callees_are_grouped_by_caller() -> None:
    def callee(caller: str, target: str, path: str | None) -> dict[str, Any]:
        return {
            "caller_name": caller,
            "caller_file": "src/a.py",
            "target_name": target,
            "target_file": path,
            "is_external": path is None,
        }

    assert _describe(
        "callees",
        "run",
        fetch_outgoing_dependencies=[
            callee("A.run", "prepare", "src/b.py"),
            callee("A.run", "print", None),
            callee("B.run", "stop", "src/a.py"),
        ],
    ) == (
        "A.run (src/a.py) calls:\n- prepare (src/b.py)\n- print (external)\n"
        "B.run (src/a.py) calls:\n- stop (src/a.py)"
    )
    many = _describe(
        "callees",
        "run",
        fetch_outgoing_dependencies=[callee("run", f"f_{index}", None) for index in range(201)],
    )
    assert "f_199" in many and "f_200" not in many
    assert many.endswith("Only the first 200 are shown; use a qualified name.")


def test_file_lists_definitions_by_kind_and_is_bounded() -> None:
    constants = [
        {"kind": "constant", "name": f"CODE_{line}", "start_line": line} for line in range(201)
    ]
    output = _describe(
        "file",
        "src/a.py",
        fetch_definitions_in_file=[
            *constants,
            {"kind": "function", "name": "get", "start_line": 300},
            {"kind": "function", "name": "post", "start_line": 310},
            {"kind": "class attribute", "name": "Client.retries", "start_line": 320},
        ],
    )

    title, functions, listed_constants, attributes = output.split("\n")
    assert title == "Definitions in src/a.py, as name:start line"
    assert functions == "Functions: get:300, post:310"
    assert listed_constants.endswith("CODE_199:199; more exist, find them by name")
    assert attributes == "Class attributes: Client.retries:320"


def test_names_list_locations_without_signatures() -> None:
    def named(kind: str, name: str) -> dict[str, Any]:
        return {
            "kind": kind,
            "name": name,
            "signature": "(secret_default=1)",
            "file_path": "src/a.py",
            "start_line": 3,
            "end_line": 9,
        }

    output = _describe(
        "names",
        "send",
        find_definitions_by_name=[
            *(named("function", f"send_{index}") for index in range(21)),
            named("constant", "SEND_LIMIT"),
        ],
    )

    assert "- function send_19 (src/a.py:3-9)\nOnly the first 20 are shown; " in output
    assert "send_20" not in output and "secret_default" not in output
    assert output.endswith("- constant SEND_LIMIT (src/a.py:3-9)")


@pytest.mark.parametrize(
    ("kind", "query", "key", "title"),
    [
        ("files", "fetch_file_paths", "file_path", "Files"),
        ("external", "fetch_external_functions", "function_name", "External functions called"),
    ],
)
def test_long_lists_are_filtered_and_bounded(
    kind: str, query: str, key: str, title: str
) -> None:
    rows = [{key: f"src/item_{index}"} for index in range(201)] + [{key: "lib/Other"}]

    everything = _describe(kind, **{query: rows})
    assert everything.startswith(f"{title}:\nsrc/item_0\n")
    assert everything.endswith("Only the first 200 are shown; narrow the list with target.")
    assert _describe(kind, "OTHER", **{query: rows}) == f'{title} matching "OTHER":\nlib/Other'


def test_architecture_lists_modules_and_warns_about_evidence() -> None:
    output = _describe(
        "architecture",
        fetch_architectural_subsystems=[
            {
                "id": 4,
                "module_title": "Transactions",
                "module_description": "Coordinates state.",
                "function_count": 12,
            },
            {"id": 5, "module_title": None, "module_description": None, "function_count": 1},
        ],
    )

    assert "not evidence" in output
    assert output.endswith(
        "- Transactions (12 functions): Coordinates state.\n"
        "- Unlabeled module (1 functions): no description"
    )


@pytest.mark.parametrize(
    ("kind", "target", "results"),
    [
        ("callers", "x", {"fetch_callers": [], "fetch_possible_callers": []}),
        ("callees", "x", {"fetch_outgoing_dependencies": []}),
        ("file", "x", {"fetch_definitions_in_file": []}),
        ("names", "x", {"find_definitions_by_name": []}),
        ("files", None, {"fetch_file_paths": []}),
        ("external", None, {"fetch_external_functions": []}),
        ("architecture", None, {"fetch_architectural_subsystems": []}),
    ],
)
def test_missing_information_is_stated(
    kind: str, target: str | None, results: dict[str, list[dict[str, Any]]]
) -> None:
    output = _describe(kind, target, **results)

    assert "stored" in output and "\n" not in output


@pytest.mark.parametrize("kind", ["callers", "callees", "file", "names"])
def test_missing_target_is_explained_without_querying(kind: str) -> None:
    with patch("app.agent.code_queries.get_neo4j_driver") as driver:
        output = asyncio.run(describe_relations(REPO, kind))

    assert output.startswith(f"{kind} needs ")
    driver.assert_not_called()


def test_callees_separate_overloads_in_one_file():
    output = _describe(
        "callees",
        "C.send",
        fetch_outgoing_dependencies=[
            dict(caller_name="C.send", caller_file="C.java", caller_line=line,
                 caller_column=4, target_name=name, target_file=None, is_external=True)
            for line, name in [(2, "first"), (7, "second")]
        ],
    )
    assert output == (
        "C.send (C.java:2:5) calls:\n- first (external)\n"
        "C.send (C.java:7:5) calls:\n- second (external)"
    )


def test_callee_query_scopes_both_ends_of_a_call():
    from app.agent.code_queries import OUTGOING_DEPENDENCIES_QUERY

    assert "caller:Function {repo_name: $repo_name}" in OUTGOING_DEPENDENCIES_QUERY
    assert "target.repo_name = $repo_name" in OUTGOING_DEPENDENCIES_QUERY
