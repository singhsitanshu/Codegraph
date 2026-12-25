"""Tests for the rules that read queries and source text."""

import re

import pytest

from app.agent.search_text import (
    TEST_PATHS,
    Term,
    block_length,
    class_pattern,
    constant_names,
    docstring_end,
    header_length,
    line_pattern,
    mapping_entry_pattern,
    only_names,
    own_attributes,
    parse_queries,
    without_docstring,
)


def test_queries_become_names_phrases_and_literals() -> None:
    queries, terms = parse_queries(
        [" Session.send() ", "Session.send()", "", "'too large'", "how is MAX_SIZE used by save_it"]
    )

    assert queries == ["Session.send()", "'too large'", "how is MAX_SIZE used by save_it"]
    assert terms == [
        Term(0, "Session.send", is_name=True),
        Term(1, "too large", is_name=False, is_quoted=True),
        Term(2, "how is MAX_SIZE used by save_it", is_name=False),
        Term(2, "MAX_SIZE", is_name=True, is_whole=False),
        Term(2, "save_it", is_name=True, is_whole=False),
    ]
    assert (terms[0].owner, terms[0].simple_name) == ("Session", "send")


def test_queries_are_bounded() -> None:
    queries, _ = parse_queries([f"name_{index} {'x' * 500}" for index in range(12)])

    assert len(queries) == 8
    assert all(len(query) == 200 for query in queries)


@pytest.mark.parametrize(
    ("path", "is_test"),
    [
        ("tests/test_app.py", True),
        ("src/pkg/conftest.py", True),
        ("web/button.spec.tsx", True),
        ("pkg/server_test.go", True),
        ("src/test/java/AppTest.java", True),
        ("src/app.py", False),
        ("src/testing.py", False),
        ("src/contest.py", False),
        ("src/latest/app.py", False),
    ],
)
def test_test_files_are_recognized(path: str, is_test: bool) -> None:
    assert (re.fullmatch(TEST_PATHS, path) is not None) is is_test


@pytest.mark.parametrize(
    ("line", "matches"),
    [
        ("class Foo(Base):", True),
        ("export default class Foo extends Base {", True),
        ("type Foo struct {", True),
        ("public final class Foo<T> {", True),
        ("class FooBar:", False),
        ("# class Foo is gone", False),
        ("return Foo()", False),
    ],
)
def test_class_declarations_are_recognized(line: str, matches: bool) -> None:
    assert (re.fullmatch(class_pattern("Foo"), line) is not None) is matches


def test_line_patterns_respect_words_case_and_line_endings() -> None:
    assert re.fullmatch(line_pattern("get", True), "x.get(1)\r")
    assert not re.fullmatch(line_pattern("get", True), "x.getint(1)")
    assert re.fullmatch(line_pattern("a.b(", False), "call a.b(c)")
    assert not re.fullmatch(line_pattern("a.b", False), "axb")
    assert re.fullmatch(line_pattern("Too Large", False, ignore_case=True), "is too large")


@pytest.mark.parametrize(
    ("line", "expected"),
    [
        ("from a import b", True),
        ('    "name",', True),
        ("    name as other,", True),
        ("export { name }", True),
        ("package = load()", False),
        ("name = 5", False),
        ("return name", False),
    ],
)
def test_lines_that_only_name_things(line: str, expected: bool) -> None:
    assert only_names(line) is expected


def test_headers_and_blocks_are_measured() -> None:
    method = ["def send(", "    self,", "    size: int = 3,", ") -> None:", "    return", "", "x = 1"]
    script = ["class Foo {", "  a() {", "  }", "}", "next();"]

    assert header_length(method) == 4
    assert block_length(method) == 5
    assert block_length(script) == 4
    assert block_length(method[:5]) is None
    assert block_length(["class Foo:", None, "x = 1"]) is None


def test_docstrings_are_found_and_removed() -> None:
    lines = ["def f():", '    """One', "    MAX_DOC_SIZE", '    """', "    return MAX_SIZE"]

    assert docstring_end(lines, 1) == 4
    assert docstring_end(["def f():", "    '''One.'''", "    pass"], 1) == 2
    assert docstring_end(["def f():", "    return 1"], 1) == 1
    assert docstring_end(["def f():", '    """never closed'], 1) == 1
    assert without_docstring("\n".join(lines)) == "def f():\n    return MAX_SIZE"


def test_referenced_names_are_extracted() -> None:
    code = 'if self.limit > MAX_SIZE:\n    self.send(config["DEBUG"], "text", TLS)'

    assert constant_names(code) == ["MAX_SIZE", "DEBUG"]
    assert own_attributes(code) == ["limit"]
    assert re.fullmatch(mapping_entry_pattern(["DEBUG", "A.B"]), '    "DEBUG": None,')
    assert not re.fullmatch(mapping_entry_pattern(["A.B"]), '"AxB": 1')
