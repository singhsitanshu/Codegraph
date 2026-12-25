"""Read from the graph all the source that a search may open.

Everything is loaded before any of it is opened, because opening must not await.
Each read is limited in how much it can return, whatever the repository holds.
"""

import asyncio
import re
from collections import Counter
from dataclasses import dataclass, field
from typing import Any

from app.agent import code_queries
from app.agent.search_candidates import Candidate, Plan, Search
from app.agent.search_text import (
    TEST_PATHS,
    class_pattern,
    constant_names,
    identifiers,
    mapping_entry_pattern,
    own_attributes,
    without_docstring,
)
from app.agent.source_reading import Span, estimate_file_tokens


MAX_CODE_CHARACTERS = 60_000
WHOLE_CHARACTERS = 800
"""Definitions up to this size are never cut into excerpts."""
MAX_LOADED_LINES = 1_500
"""Of a longer definition only the start and the lines around matches are loaded."""
START_LINES = 200
LINES_AROUND_MATCH = 20
MAX_LOADED_MATCHES = 12
CLASS_LINES = 250

MAX_VALUE_CHARACTERS = 200
MAX_VALUE_LINES = 12
MAX_CONSTANT_NAMES = 60
MAX_REFERRED_NAMES = 600
MAX_REFERRED_VALUES = 60
MAX_MAPPING_ENTRIES = 20

_BOILERPLATE = re.compile(r"getLogger|TypeVar|ParamSpec|NewType|TYPE_CHECKING")


@dataclass(slots=True)
class Lines:
    """Exact lines of a file from ``start_line`` on.

    ``None`` stands for a line that was not loaded or is too long to show.
    """

    file_id: str
    file_path: str
    file_lines: int
    start_line: int
    lines: list[str | None]


@dataclass(slots=True)
class Values:
    """Short values, and the chosen functions whose code refers to them."""

    lines: Lines
    used_by: set[str]


@dataclass(slots=True)
class Sources:
    """The source that one search may open."""

    code: dict[str, str] = field(default_factory=dict)
    """Code of definitions by node, without those too large to load."""
    lines: dict[int, Lines] = field(default_factory=dict)
    """Lines of a large definition or loose code, by candidate identity."""
    classes: dict[tuple[str, str], Lines] = field(default_factory=dict)
    """Class declarations, by file and qualified class name."""
    values: list[Values] = field(default_factory=list)
    called: list[dict[str, Any]] = field(default_factory=list)
    """Where the functions that the chosen ones call are."""
    file_tokens: dict[str, int] = field(default_factory=dict)


def span_of(record: dict[str, Any]) -> Span:
    return Span(
        start=(record["start_line"], record["start_column"]),
        end=(record["end_line"], record["end_column"]),
    )


async def load_sources(search: Search, plan: Plan, max_called: int) -> Sources:
    """Load what ``plan`` may open, and up to ``max_called`` callees of each function."""

    chosen = plan.all
    definitions = [item for item in chosen if item.record is not None]
    functions = [item.node_id for item in definitions if item.kind == "function"]
    code, lines, classes, called = await asyncio.gather(
        code_queries.fetch_definition_code(
            search.repo_name, [item.node_id for item in definitions], MAX_CODE_CHARACTERS
        ),
        _load_lines(search.repo_name, chosen),
        _load_classes(search.repo_name, chosen),
        code_queries.fetch_called_functions(search.repo_name, functions, max_called)
        if max_called and functions
        else _nothing(),
    )
    sources = Sources(code=code, lines=lines, classes=classes, called=called)
    sources.values = await _load_values(search.repo_name, definitions, code)

    sizes: dict[str, list[tuple[Span, int]]] = {
        path: []
        for path in {
            *(item.file_path for item in chosen),
            *(values.lines.file_path for values in sources.values),
        }
    }
    if sizes:
        for record in await code_queries.fetch_definition_sizes(
            search.repo_name, list(sizes)
        ):
            sizes[record["file_path"]].append((span_of(record), record["characters"]))
    sources.file_tokens = {path: estimate_file_tokens(item) for path, item in sizes.items()}
    return sources


async def _nothing() -> list[dict[str, Any]]:
    return []


def _wanted_ranges(item: Candidate) -> list[tuple[int, int]]:
    """Return the lines to load for ``item``: all of them, or those around matches."""

    if item.end_line - item.start_line < MAX_LOADED_LINES:
        return [(item.start_line, item.end_line)]
    # The last matches are as likely to be code as the first ones.
    matches = sorted(item.lines)
    if len(matches) > MAX_LOADED_MATCHES:
        half = MAX_LOADED_MATCHES // 2
        matches = [*matches[:half], *matches[-half:]]
    return [
        (item.start_line, item.start_line + START_LINES - 1),
        *(
            (
                max(item.start_line, line - LINES_AROUND_MATCH),
                min(item.end_line, line + LINES_AROUND_MATCH),
            )
            for line in matches
        ),
    ]


async def _load_lines(repo_name: str, chosen: list[Candidate]) -> dict[int, Lines]:
    """Load the exact lines of what may have to be shown in part."""

    ranges = [
        (item, start, end)
        for item in chosen
        if item.kind == "lines"
        or (item.record is not None and item.record["characters"] > WHOLE_CHARACTERS)
        for start, end in _wanted_ranges(item)
    ]
    if not ranges:
        return {}
    records = await code_queries.fetch_source_lines(
        repo_name,
        [
            {
                "index": index,
                "file_path": item.file_path,
                "start_line": start,
                "end_line": end,
            }
            for index, (item, start, end) in enumerate(ranges)
        ],
    )
    loaded: dict[int, Lines] = {}
    for record in records:
        item, start, _ = ranges[record["range_index"]]
        found = loaded.setdefault(
            id(item),
            Lines(record["file_id"], item.file_path, record["file_lines"], item.start_line, []),
        )
        offset = start - item.start_line
        end = offset + len(record["lines"])
        found.lines += [None] * (end - len(found.lines))
        found.lines[offset:end] = record["lines"]
    return loaded


async def _load_classes(
    repo_name: str, chosen: list[Candidate]
) -> dict[tuple[str, str], Lines]:
    """Load the chosen classes and the declarations around the chosen methods."""

    before = {
        (item.file_path, item.name): item.members[0][1] if item.members else None
        for item in chosen
        if item.kind == "class"
    }
    for item in chosen:
        if item.record is not None and (owner := item.name.rpartition(".")[0]):
            before.setdefault((item.file_path, owner), item.start_line)
    if not before:
        return {}
    keys = list(before)
    records = await code_queries.fetch_class_headers(
        repo_name,
        [
            {
                "index": index,
                "file_path": key[0],
                "pattern": class_pattern(key[1].rpartition(".")[2]),
                "before_line": before[key],
            }
            for index, key in enumerate(keys)
        ],
        CLASS_LINES,
    )
    return {
        keys[record["class_index"]]: Lines(
            record["file_id"], keys[record["class_index"]][0], record["file_lines"],
            record["start_line"], record["lines"],
        )
        for record in records
    }


@dataclass(slots=True)
class _ValueRange:
    file_path: str
    start_line: int
    end_line: int
    used_by: set[str]


@dataclass(slots=True)
class _References:
    """The names one function's code mentions."""

    function: Candidate
    constants: list[str]
    names: set[str]
    attributes: set[str]

    def refers_to(self, record: dict[str, Any], is_unique: bool) -> bool:
        """Tell whether the code means the variable in ``record``."""

        owner, _, name = record["name"].rpartition(".")
        if self.function.file_path == record["file_path"]:
            if record["kind"] == "constant" and name in self.names:
                return True
            if owner == self.function.name.rpartition(".")[0] and name in self.attributes:
                return True
        # From elsewhere, only a name that means one thing in the repository.
        return is_unique and name in self.constants


async def _load_values(
    repo_name: str, definitions: list[Candidate], code: dict[str, str]
) -> list[Values]:
    """Find the short constants and defaults that the chosen functions refer to."""

    references = []
    for item in definitions:
        if item.kind == "function" and item.node_id in code:
            text = without_docstring(code[item.node_id])
            references.append(
                _References(
                    item, constant_names(text), set(identifiers(text)), set(own_attributes(text))
                )
            )
    if not references:
        return []
    constants = list(
        dict.fromkeys(name for reference in references for name in reference.constants)
    )[:MAX_CONSTANT_NAMES]
    names = dict.fromkeys(
        [*constants, *(name for reference in references for name in sorted(reference.names))]
    )
    records = await code_queries.fetch_short_values(
        repo_name,
        list(names)[:MAX_REFERRED_NAMES],
        constants,
        list(dict.fromkeys(reference.function.file_path for reference in references)),
        TEST_PATHS,
        MAX_VALUE_CHARACTERS,
        MAX_REFERRED_VALUES,
    )
    simple_names = [record["name"].rpartition(".")[2] for record in records]
    copies = Counter(simple_names)
    found = []
    known = set()
    for name, record in zip(simple_names, records, strict=True):
        used_by = {
            reference.function.node_id
            for reference in references
            if reference.refers_to(record, copies[name] == 1)
        }
        if used_by and not _BOILERPLATE.search(record["code"]):
            known.add(name)
            found.append(
                _ValueRange(
                    record["file_path"], record["start_line"], record["end_line"], used_by
                )
            )
    keys = [name for name in constants if name not in known]
    found += await _find_mapping_entries(repo_name, references, keys)

    ranges = _join_neighbours(found)
    if not ranges:
        return []
    lines = await code_queries.fetch_source_lines(
        repo_name,
        [
            {
                "index": index,
                "file_path": item.file_path,
                "start_line": item.start_line,
                "end_line": item.end_line,
            }
            for index, item in enumerate(ranges)
        ],
    )
    return [
        Values(
            Lines(
                record["file_id"], item.file_path, record["file_lines"], item.start_line,
                record["lines"],
            ),
            item.used_by,
        )
        for record in lines
        for item in [ranges[record["range_index"]]]
    ]


async def _find_mapping_entries(
    repo_name: str, references: list[_References], keys: list[str]
) -> list[_ValueRange]:
    """Find defaults that are kept as entries of a mapping, under one key each."""

    if not keys:
        return []
    records = await code_queries.fetch_mapping_entries(
        repo_name,
        [f"{quote}{key}{quote}" for key in keys for quote in "\"'"],
        mapping_entry_pattern(keys),
        TEST_PATHS,
        MAX_MAPPING_ENTRIES,
    )
    found = [record["text"].split(":")[0].strip("\"' \t") for record in records]
    return [
        _ValueRange(
            record["file_path"],
            record["line"],
            record["line"],
            {item.function.node_id for item in references if key in item.constants},
        )
        for key, record in zip(found, records, strict=True)
        if found.count(key) == 1
    ]


def _join_neighbours(values: list[_ValueRange]) -> list[_ValueRange]:
    """Join values at most a line apart, so that they are shown together."""

    joined: list[_ValueRange] = []
    for value in sorted(values, key=lambda item: (item.file_path, item.start_line)):
        last = joined[-1] if joined else None
        if (
            last is not None
            and last.file_path == value.file_path
            and value.start_line <= last.end_line + 2
            and value.end_line - last.start_line < MAX_VALUE_LINES
        ):
            last.end_line = max(last.end_line, value.end_line)
            last.used_by |= value.used_by
        else:
            joined.append(value)
    return joined
