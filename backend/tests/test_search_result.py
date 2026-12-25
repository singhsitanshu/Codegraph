"""Tests for opening what a search chose, within its token budget."""

from typing import Any

import pytest

from app.agent.hybrid import _open
from app.agent.search_candidates import Candidate, Plan, Search
from app.agent.search_result import SOURCE_BUDGET, Result
from app.agent.search_sources import Lines, Sources, Values
from app.agent.search_text import parse_queries
from app.agent.source_reading import OpenedDefinition, SourceReading, Span
from app.tokens import count_tokens


def _search(*queries: str) -> Search:
    kept, terms = parse_queries(queries)
    return Search("owner/repository", kept, terms, path=None, include_tests=False)


def _definition(
    search: Search, name: str, code: str, *, start: int = 1, path: str = "src/app.py"
) -> Candidate:
    lines = code.split("\n")
    record: dict[str, Any] = {
        "node_id": f"{path}:{name}:{start}",
        "kind": "function",
        "name": name,
        "file_path": path,
        "start_line": start,
        "start_column": 0,
        "end_line": start + len(lines) - 1,
        "end_column": len(lines[-1]),
        "characters": len(code),
        "is_stub": False,
    }
    item = search.definition(record)
    item.add(0, 100)
    return item


def _lines(code: str, *, start: int = 1, path: str = "src/app.py") -> Lines:
    lines = code.split("\n")
    return Lines(f"file:{path}", path, start + len(lines) + 100, start, list(lines))


def _shown_lines(reading: SourceReading) -> set[int]:
    return {
        line
        for item in reading.definitions
        for line in range(item.span.start[0], item.span.end[0] + 1)
    }


def _large_function(length: int, **changed: str) -> str:
    lines = ["def work(size):", *(f"    step_{index} = size + {index}" for index in range(length))]
    for key, line in changed.items():
        lines[int(key.removeprefix("line_")) - 1] = line
    return "\n".join(lines)


def test_large_definition_shows_its_start_and_the_code_that_matched() -> None:
    search = _search("work", "retry_limit")
    code = _large_function(900, line_700="    retry_limit = 3")
    item = _definition(search, "work", code)
    reading = SourceReading()
    result = Result(search, Sources({item.node_id: code}, {id(item): _lines(code)}), reading)
    item.add(1, 45, 700)

    result.open(item, SOURCE_BUDGET)

    (text,) = result.blocks
    assert "only parts are shown" in text and "src/app.py:1-901" in text
    assert "def work(size):" in text and "    retry_limit = 3" in text
    assert {1, 700} <= _shown_lines(reading) and 300 not in _shown_lines(reading)
    assert count_tokens(text) <= SOURCE_BUDGET


def test_code_too_large_to_load_is_still_shown_around_a_late_match() -> None:
    search = _search("needle")
    code = _large_function(5_000, line_4900="    needle = 1")
    item = _definition(search, "work", code)
    item.add(0, 55, 4_900)
    lines = _lines(code)
    lines.lines[200:4_880] = [None] * 4_680
    reading = SourceReading()
    result = Result(search, Sources(code={}, lines={id(item): lines}), reading)

    result.open(item, 600)

    assert "    needle = 1" in result.blocks[0]
    assert 4_900 in _shown_lines(reading)
    assert result.used <= 600


def test_code_is_preferred_to_the_documentation_that_mentions_the_same_name() -> None:
    documentation = [f"    max_age is explained at length in part {i}" for i in range(400)]
    code = "\n".join(
        ["def send(max_age):", '    """Send.', *documentation, '    """', "    return cache(max_age)"]
    )
    search = _search("send", "max_age")
    item = _definition(search, "send", code)
    item.add(1, 45, 3)
    reading = SourceReading()
    result = Result(search, Sources({item.node_id: code}, {id(item): _lines(code)}), reading)

    result.open(item, 400)

    assert "return cache(max_age)" in result.blocks[0]
    assert "in part 200" not in result.blocks[0]


def test_many_large_classes_stay_within_the_budget() -> None:
    names = [f"VeryLongDescriptiveClassName{index}" for index in range(8)]
    search = _search(*names)
    sources = Sources()
    plan = Plan()
    for query, name in enumerate(names):
        path = f"src/some/deeply/nested/package/module_{query}.py"
        members = [(f"method_with_a_long_name_{i}", 60 + i * 10) for i in range(80)]
        item = Candidate("class", name, path, 60, 850, False, members=members)
        item.add(query, 100)
        body = [f"    attribute_{i}: dict[str, list[int]] = {{'key': [{i}]}}" for i in range(50)]
        code = "\n".join([f"class {name}(Base):", *body, *["    x = 1"] * 200])
        sources.classes[path, name] = _lines(code, path=path)
        plan.first.append(item)
    reading = SourceReading()
    result = Result(search, sources, reading)

    _open(result, plan)

    assert result.used <= SOURCE_BUDGET
    assert count_tokens("\n\n".join(result.blocks)) <= SOURCE_BUDGET
    text = "\n".join(result.blocks)
    assert sum(f"class {name}(Base):" in text for name in names) >= 6


@pytest.mark.parametrize("kind", ["lines", "function"])
def test_overlong_lines_are_never_opened(kind: str) -> None:
    search = _search("needle")
    reading = SourceReading()
    # The database replaces lines that are too long to show.
    lines = Lines("file", "dist/app.js", 1, 1, [None])
    if kind == "lines":
        item = Candidate("lines", "top-level code", "dist/app.js", 1, 4, False)
    else:
        item = _definition(search, "work", "x" * 5_000, path="dist/app.js")
    item.add(0, 55, 1)
    result = Result(search, Sources(lines={id(item): lines}), reading)

    result.open(item, SOURCE_BUDGET)

    assert result.blocks == [] and reading.definitions == [] and not result.opened


def test_long_loose_lines_are_reduced_to_the_match() -> None:
    search = _search("needle")
    item = Candidate("lines", "top-level code", "src/app.py", 1, 6, False)
    item.add(0, 55, 3)
    code = "\n".join(["filler " * 120, "filler " * 120, "needle()", "filler " * 120])
    reading = SourceReading()
    result = Result(search, Sources(lines={id(item): _lines(code)}), reading)

    result.open(item, 100)

    assert _shown_lines(reading) == {3}
    assert result.used <= 100


def test_values_are_opened_only_for_opened_code_and_only_once() -> None:
    search = _search("work")
    code = "def work():\n    return LIMIT"
    item = _definition(search, "work", code, start=5)
    unopened = _definition(search, "other", code, start=50)
    values = [
        Values(_lines("LIMIT = 3\nOTHER = 4"), {item.node_id}),
        Values(_lines("UNUSED = 1", start=90), {unopened.node_id}),
    ]
    reading = SourceReading()
    result = Result(search, Sources(code={item.node_id: code}, values=values), reading)

    result.open(item, SOURCE_BUDGET)
    result.open_values()
    result.open_values()

    text = "\n".join(result.blocks)
    assert text.count("LIMIT = 3\nOTHER = 4") == 1 and "UNUSED" not in text
    assert [entry.kind for entry in reading.definitions] == ["function", "excerpt"]
    assert reading.tokens_used == count_tokens(code) + count_tokens("LIMIT = 3\nOTHER = 4")


def test_source_limit_is_reported_once() -> None:
    search = _search("work")
    code = "def work():\n    return 1"
    items = [_definition(search, "work", code, path=f"src/{index}.py") for index in range(3)]
    spent = OpenedDefinition("id", "function", "f", "f.py", Span((1, 0), (2, 0)), 12_000)
    reading = SourceReading(definitions=[spent], file_tokens={"f.py": 0})
    result = Result(search, Sources(code={item.node_id: code for item in items}), reading)

    _open(result, Plan(first=items))

    assert reading.limit_reached and reading.definitions == [spent]
    assert ["Source limit reached" in block for block in result.blocks] == [True]
