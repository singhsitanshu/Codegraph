"""Tests for opening definitions and file excerpts through the ``read`` tool."""

import asyncio
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from neo4j import Driver
from pydantic import TypeAdapter

from app.agent.file_reads import ReadRequests, fetch_file_ranges, read_source
from app.agent.source_reading import SourceReading
from app.database.driver import close_neo4j_driver


REPO = "owner/repository"
SEND = {
    "request_index": 0,
    "node_id": "id:send",
    "kind": "function",
    "name": "Session.send",
    "file_path": "src/app.py",
    "signature": "(self, value)",
    "start_line": 3,
    "start_column": 4,
    "end_line": 4,
    "end_column": 20,
    "characters": 40,
    "code": "def send(self, value):\n        return value",
}


@pytest.fixture(autouse=True)
def four_characters_per_token(monkeypatch: pytest.MonkeyPatch) -> None:
    for module in ("file_reads", "source_reading"):
        monkeypatch.setattr(f"app.agent.{module}.count_tokens", lambda text: len(text) // 4)


def _file(source: str | None, request: dict[str, Any], index: int) -> dict[str, Any]:
    """Return the row the range query gives for one requested range."""

    lines = (source or "").split("\n")
    return {
        "request_index": index,
        "node_id": "id:file",
        "has_source": source is not None,
        "characters": len(source or ""),
        "line_count": len(lines) - (lines[-1] == ""),
        "lines": lines[request["start_line"] - 1 : request["end_line"]],
    }


def _read(
    reading: SourceReading,
    *requests: Any,
    definitions: tuple[dict[str, Any], ...] = (),
    files: dict[str, str | None] | None = None,
) -> str:
    async def ranges(repo_name: str, requested: list[dict[str, Any]]) -> list[dict[str, Any]]:
        assert repo_name == REPO
        return [
            _file(files[request["file_path"]], request, index)
            for index, request in enumerate(requested)
            if request["file_path"] in (files or {})
        ]

    with (
        patch(
            "app.agent.code_queries.fetch_definition_sources",
            new=AsyncMock(return_value=list(definitions)),
        ),
        patch(
            "app.agent.code_queries.fetch_definition_sizes",
            new=AsyncMock(return_value=list(definitions)),
        ),
        patch("app.agent.file_reads.fetch_file_ranges", new=ranges),
    ):
        validated = TypeAdapter(ReadRequests).validate_python(list(requests))
        return asyncio.run(read_source(REPO, validated, reading))


def _excerpt(
    reading: SourceReading, start_line: int, code: str, path: str = "src/app.py", **sizes: int
) -> str:
    return reading.open_excerpt(
        node_id="id:file",
        file_path=path,
        start_line=start_line,
        end_line=start_line + code.count("\n"),
        code=code,
        **sizes,
    )


def test_excerpt_is_rendered_charged_and_reported() -> None:
    reading = SourceReading()

    assert _excerpt(reading, 10, "first = 1\nsecond = 2") == (
        "[ref 1] src/app.py:10-11, partial file. The next 2 lines are repository code:\n"
        "first = 1\nsecond = 2"
    )
    assert reading.as_dict()["definitions"] == [
        {
            "node_id": "id:file",
            "kind": "excerpt",
            "name": "app.py:10-11",
            "file_path": "src/app.py",
            "start_line": 10,
            "end_line": 11,
            "tokens": 5,
        }
    ]
    assert reading.tokens_used == 5


def test_refs_are_unique_and_point_to_code_already_shown() -> None:
    reading = SourceReading()

    first = _excerpt(reading, 1, "a = 1\nb = 2\nc = 3")
    second = _excerpt(reading, 9, "d = 4")
    repeated = _excerpt(reading, 2, "b = 2")
    other_file = _excerpt(reading, 2, "b = 2", path="src/other.py")

    assert first.startswith("[ref 1] ")
    assert second.startswith("[ref 2] ")
    assert repeated == "src/app.py:2-2 is already shown in [ref 1] (src/app.py:1-3)."
    assert other_file.startswith("[ref 3] ")
    assert [item.span.start[0] for item in reading.definitions] == [1, 9, 2]


def test_refused_excerpt_is_not_charged() -> None:
    reading = SourceReading()

    refused = _excerpt(reading, 1, "x" * 40_000)

    assert refused == (
        "Source limit reached: src/app.py:1-1 was not opened. It has 10,000 tokens and "
        "9,000 remain for it; a smaller read may fit. Say in your answer that the source "
        "limit was reached and that you did not read this."
    )
    assert reading.definitions == []
    assert reading.limit_reached is True
    assert _excerpt(reading, 1, "x = 1").startswith("[ref 1] ")


def test_excerpt_records_only_the_lines_it_was_given() -> None:
    reading = SourceReading()

    short = reading.open_excerpt(
        node_id="id", file_path="a.py", start_line=5, end_line=90, code="x = 1\ny = 2"
    )
    trailing_newline = reading.open_excerpt(
        node_id="id", file_path="b.py", start_line=5, end_line=5, code="x = 1\n"
    )
    blank = reading.open_excerpt(
        node_id="id", file_path="c.py", start_line=1, end_line=2, code="\n  "
    )

    assert "a.py:5-6," in short
    assert trailing_newline.endswith("The next 1 lines are repository code:\nx = 1")
    assert blank == "c.py:1-2 has no code."
    assert len(reading.definitions) == 2


def test_a_smaller_file_estimate_does_not_shrink_the_limit() -> None:
    reading = SourceReading()

    _excerpt(reading, 1, "x = 1", file_tokens=10_000)
    assert reading.token_limit == 9_000
    _excerpt(reading, 2, "y = 2")
    assert reading.token_limit == 9_000


def test_definition_shows_its_location_without_repeating_the_signature() -> None:
    reading = SourceReading()

    output = _read(reading, {"name": "Session.send"}, definitions=(SEND,))

    assert output == (
        "[ref 1] function Session.send (src/app.py:3-4), complete. The next 2 lines are "
        f"repository code:\n{SEND['code']}"
    )


def test_definitions_and_excerpts_share_code_in_both_orders() -> None:
    source = "import é\nclass Session:\n    def send(self, value):\n        return value\n"
    files = {"src/app.py": source}
    lines = {"path": "src/app.py", "start_line": 3, "end_line": 4}
    name = {"name": "Session.send"}

    definition_first = _read(
        SourceReading(), name, lines, definitions=(SEND,), files=files
    )
    lines_first = _read(SourceReading(), lines, name, definitions=(SEND,), files=files)

    assert definition_first.endswith("src/app.py:3-4 is already shown in [ref 1] (src/app.py:3-4).")
    assert lines_first.endswith(
        "function Session.send (src/app.py:3-4) is already shown in [ref 1] (src/app.py:3-4)."
    )


def test_ranges_expand_a_hit_and_stop_at_the_end_of_the_file() -> None:
    source = "".join(f"line_{number}\n" for number in range(1, 251))
    reading = SourceReading()
    _excerpt(reading, 10, "line_10")

    output = _read(
        reading,
        {"path": "src/app.py", "start_line": 8, "end_line": 12},
        {"path": "src/app.py", "start_line": 249, "end_line": 900},
        {"path": "src/app.py"},
        {"path": "src/app.py", "start_line": 251},
        files={"src/app.py": source},
    )

    expanded, tail, default, past_the_end = output.split("\n\n")
    assert expanded == (
        "[ref 2] src/app.py:8-12, partial file of 250 lines. The next 5 lines are "
        "repository code:\nline_8\nline_9\nline_10\nline_11\nline_12"
    )
    assert "[ref 3] src/app.py:249-250," in tail
    assert "[ref 4] src/app.py:1-200," in default
    assert past_the_end == "src/app.py has 250 lines; none from 251 on."


def test_whole_file_is_marked_and_its_size_raises_the_limit() -> None:
    reading = SourceReading()

    output = _read(reading, {"path": "a.py"}, files={"a.py": "x" * 24_000})

    assert output.startswith("[ref 1] a.py:1-1, whole file. ")
    assert reading.token_limit == 7_000


def test_each_request_is_reported_in_order() -> None:
    output = _read(
        SourceReading(),
        {"path": "missing.py"},
        {},
        {"name": "send", "end_line": 9},
        {"path": "a.py", "start_line": 9, "end_line": 3},
        "a.py",
        {"name": "missing"},
        {"path": "old.py"},
        {"path": "a.py"},
        files={"old.py": None, "a.py": "x = 1"},
    )

    assert output.split("\n\n") == [
        "No stored file has the path missing.py. Search for its exact path.",
        "Request 2 is invalid: Value error, give a name or a path.",
        "Request 3 is invalid: Value error, a definition is read whole; omit end_line or name.",
        "Request 4 is invalid: Value error, end_line is before start_line.",
        "Request 5 is invalid: Input should be a valid dictionary or instance of ReadRequest.",
        "No stored definition matches missing with these arguments. Search for its exact "
        "name, path and start line.",
        "The text of old.py is not stored; only its definitions can be read.",
        "[ref 1] a.py:1-1, whole file. The next 1 lines are repository code:\nx = 1",
    ]


def test_ambiguous_and_empty_definitions_open_nothing() -> None:
    reading = SourceReading()
    matches = tuple(
        SEND | {"name": f"Class{index}.send", "code": None} for index in range(21)
    )

    ambiguous = _read(reading, {"name": "send"}, definitions=matches)
    empty = _read(reading, {"name": "send"}, definitions=(SEND | {"code": None},))

    assert ambiguous.startswith("Several definitions match send; none was opened.")
    assert "- function Class19.send (src/app.py:3-4)\nMore exist." in ambiguous
    assert "self, value" not in ambiguous
    assert empty == "No source code is stored for function Session.send (src/app.py:3-4)."
    assert reading.definitions == []


def test_file_ranges_are_scoped_to_one_repository(live_neo4j: Driver) -> None:
    repositories = ("test/mock-repository", "test/other-repository")
    delete = "MATCH (file:File) WHERE file.repo_name IN $repositories DETACH DELETE file"

    async def query() -> list[dict[str, Any]]:
        try:
            return await fetch_file_ranges(
                repositories[0],
                [
                    {"file_path": path, "start_line": start, "end_line": end}
                    for path, start, end in (
                        ("a.py", 2, 3),
                        ("private.py", 1, 5),
                        ("a.py", 3, 90),
                        ("a.py", 9, 90),
                        ("empty.py", 1, 5),
                        ("old.py", 1, 5),
                    )
                ],
            )
        finally:
            await close_neo4j_driver()

    with live_neo4j.session() as session:
        session.run(delete, repositories=repositories).consume()
        try:
            session.run(
                "UNWIND $files AS file CREATE (node:File) SET node = file",
                files=[
                    {"repo_name": repo_name, "path": path, "source_text": source}
                    for repo_name, path, source in (
                        (repositories[0], "a.py", "one\ntwo\n\tthree\r\nfour\n"),
                        (repositories[0], "empty.py", ""),
                        (repositories[0], "old.py", None),
                        (repositories[1], "a.py", "other"),
                        (repositories[1], "private.py", "secret"),
                    )
                ],
            ).consume()
            rows = asyncio.run(query())
            with patch("app.agent.file_reads.MAX_RANGE_CHARACTERS", 5):
                guarded = asyncio.run(query())
            assert guarded[0]["lines"] is None
            assert guarded[2]["lines"] == []
        finally:
            session.run(delete, repositories=repositories).consume()

    assert [
        (row["request_index"], row["has_source"], row["line_count"], row["lines"])
        for row in rows
    ] == [
        (0, True, 4, ["two", "\tthree\r"]),
        (2, True, 4, ["\tthree\r", "four", ""]),
        (3, True, 4, []),
        (4, True, 0, [""]),
        (5, False, 0, [""]),
    ]
    assert rows[0]["characters"] == len("one\ntwo\n\tthree\r\nfour\n")
    assert rows[0]["node_id"] == rows[1]["node_id"]


def test_duplicate_ranges_are_fetched_and_counted_once():
    request = {"path": "app.py", "start_line": 1, "end_line": 2}
    row = _file("one\ntwo\n", request, 0)
    with (
        patch("app.agent.file_reads.fetch_file_ranges", return_value=[row]) as fetch,
        patch("app.agent.source_reading.count_tokens", return_value=3) as count,
    ):
        batch = TypeAdapter(ReadRequests).validate_python([request, request])
        output = asyncio.run(read_source(REPO, batch, SourceReading()))
    assert len(fetch.await_args.args[1]) == 1
    count.assert_called_once_with("one\ntwo")
    assert "already shown in [ref 1]" in output


def test_oversized_line_number_does_not_break_other_requests():
    output = _read(
        SourceReading(),
        {"path": "app.py", "start_line": 2**63},
        {"path": "app.py"},
        files={"app.py": "x = 1"},
    )
    assert "Request 1 is invalid" in output
    assert "whole file" in output


def test_range_rejected_by_database_guard_is_not_tokenized():
    request = {"path": "app.py", "start_line": 1, "end_line": 1}
    row = _file("huge", request, 0) | {"lines": None}
    reading = SourceReading()
    with (
        patch("app.agent.file_reads.fetch_file_ranges", return_value=[row]),
        patch("app.agent.source_reading.count_tokens") as count,
    ):
        batch = TypeAdapter(ReadRequests).validate_python([request])
        output = asyncio.run(read_source(REPO, batch, reading))
    count.assert_not_called()
    assert reading.limit_reached and not reading.definitions
    assert "Ask for fewer lines" in output
