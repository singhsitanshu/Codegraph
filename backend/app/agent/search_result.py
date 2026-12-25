"""Open what a search chose, piece by piece, within a token budget.

Every piece of source goes through ``SourceReading``, which charges it to the
question and cites it. That happens on opening, so a piece is measured first and
opened only if it fits. Nothing here awaits, so concurrent tool calls cannot
interleave.
"""

import re
from collections.abc import Iterable
from typing import Any

from app.agent.search_candidates import Candidate, Search
from app.agent.search_sources import Lines, Sources, span_of
from app.agent.search_text import block_length, docstring_end, header_length, words
from app.agent.source_reading import OpenedDefinition, SourceReading, Span
from app.tokens import count_tokens


SOURCE_BUDGET = 1_700
"""Tokens for source with its labels. Locations and notes get the rest of a result."""
LABEL_TOKENS = 35
"""What the reference above each piece of source takes, besides names and paths."""
MAX_CLASS_TOKENS = 500
"""For the declaration of a class that does not fit whole."""
MAX_CLASS_BODY_LINES = 40
MAX_METHODS_TOKENS = 200
MAX_VALUES_TOKENS = 250
MAX_SIGNATURE_LINES = 25
MIN_PARTIAL_TOKENS = 400
"""Smaller definitions are shown whole or not at all."""
MAX_PLACES = 4
"""Places shown inside one large definition, besides its start."""

_WITHOUT_BASES = re.compile(
    r"\s*(?:export\s+)?(?:default\s+)?class\s+[\w$]+\s*[:{]?\s*"
)

_METHOD_START = re.compile(r"\s*(?:@|(?:async\s+)?def\b)")


def _text(lines: Iterable[str | None]) -> str:
    return "\n".join(line or "" for line in lines)


def _class_length(source: Lines) -> int | None:
    """Return the number of lines of a class, unless not all of them were loaded."""

    length = block_length(source.lines)
    if length is None and None not in source.lines:
        if source.start_line + len(source.lines) > source.file_lines:
            return len(source.lines)  # it is the last thing in its file
    return length


def _label_tokens(*parts: str) -> int:
    """Return at least what the reference and location above some source take."""

    return LABEL_TOKENS + count_tokens(" ".join(parts))


def within(texts: list[str], budget: int) -> list[str]:
    """Keep the leading ``texts`` that fit in ``budget`` tokens, with separators."""

    kept = []
    for text in texts:
        budget -= count_tokens(text) + 1
        if budget < 0:
            break
        kept.append(text)
    return kept


class Result:
    """The source opened for one search."""

    def __init__(self, search: Search, sources: Sources, reading: SourceReading) -> None:
        self._search = search
        self._sources = sources
        self._reading = reading
        self._before = len(reading.definitions)
        self._refused = False
        self.used = 0
        self.blocks: list[str] = []
        self.opened: set[int] = set()
        """The candidates that were opened, by identity."""

    @property
    def remaining(self) -> int:
        return SOURCE_BUDGET - self.used

    def _add(self, block: str) -> None:
        self.blocks.append(block)
        self.used += count_tokens(block) + 1

    def _file_tokens(self, file_path: str) -> int:
        return self._sources.file_tokens.get(file_path, 0)

    def _may_open(self, definition: OpenedDefinition) -> bool:
        """Tell whether to open this, given what the question may still read.

        The first piece over that limit is tried all the same, so that the
        refusal is recorded and reported once.
        """

        limit = self._reading.limit_with(definition, self._file_tokens(definition.file_path))
        if self._reading.tokens_used + definition.tokens <= limit:
            return True
        first, self._refused = not self._refused, True
        return first

    def open(self, item: Candidate, allowance: int, whole_only: bool = False) -> None:
        """Open as much of ``item`` as ``allowance`` permits, if anything."""

        if item.kind == "class":
            block = self._open_class(item, allowance)
        elif item.kind == "lines":
            block = self._open_loose_lines(item, allowance)
        else:
            block = self._open_definition(item, allowance, whole_only)
        if block is not None:
            self.opened.add(id(item))
        if block:
            self._add(block)

    def size(self, item: Candidate) -> int:
        """Return the tokens it would take to show all of ``item``, or an estimate."""

        if item.record is not None:
            return item.estimated_tokens
        if item.kind == "class":
            source = self._sources.classes.get((item.file_path, item.name))
        else:
            source = self._sources.lines.get(id(item))
        if source is None:
            return 0
        return count_tokens(_text(source.lines[: _class_length(source)]))

    # Excerpts

    def _excerpt(self, source: Lines, start: int, end: int) -> OpenedDefinition | None:
        """Describe lines ``start`` to ``end``, up to the first that is missing.

        Blank lines around them are left out.
        """

        lines = source.lines[start - source.start_line : end - source.start_line + 1]
        if None in lines:
            lines = lines[: lines.index(None)]
        filled = [index for index, line in enumerate(lines) if line.strip()]
        if not filled:
            return None
        first, last = lines[filled[0]], lines[filled[-1]]
        return OpenedDefinition(
            node_id=source.file_id,
            kind="excerpt",
            name="",
            file_path=source.file_path,
            span=Span(
                (start + filled[0], len(first) - len(first.lstrip())),
                (start + filled[-1], len(last.rstrip().encode())),
            ),
            tokens=count_tokens(_text(lines[filled[0] : filled[-1] + 1])),
        )

    def _open_lines(self, source: Lines, start: int, end: int, allowance: int) -> str:
        """Open lines ``start`` to ``end`` if they fit and are not shown yet."""

        excerpt = self._excerpt(source, start, end)
        if (
            excerpt is None
            or excerpt.tokens + _label_tokens(source.file_path) > allowance
            or self._reading.find_containing(excerpt)
            or not self._may_open(excerpt)
        ):
            return ""
        start, end = excerpt.span.start[0], excerpt.span.end[0]
        return self._reading.open_excerpt(
            node_id=source.file_id,
            file_path=source.file_path,
            start_line=start,
            end_line=end,
            code=_text(source.lines[start - source.start_line : end - source.start_line + 1]),
            file_tokens=self._file_tokens(source.file_path),
            file_lines=source.file_lines,
        )

    def _open_ranges(
        self, source: Lines, ranges: list[tuple[int, int]], allowance: int
    ) -> list[str]:
        """Open half-open ranges of indexes into the lines of ``source``."""

        blocks = []
        for start, end in ranges:
            block = self._open_lines(
                source, source.start_line + start, source.start_line + end - 1, allowance
            )
            if block:
                allowance -= count_tokens(block) + 1
                blocks.append(block)
        return blocks

    def _open_loose_lines(self, item: Candidate, allowance: int) -> str | None:
        source = self._sources.lines.get(id(item))
        if source is None:
            return None
        end = source.start_line + len(source.lines) - 1
        if block := self._open_lines(source, item.start_line, end, allowance):
            return block
        # The matching line may still fit on its own.
        line = min(item.lines)
        return self._open_lines(source, line, line, allowance) or None

    # Definitions

    def _open_definition(
        self, item: Candidate, allowance: int, whole_only: bool
    ) -> str | None:
        """Return the text for a definition, or ``""`` if this result has it already.

        ``None`` means that nothing was opened.
        """

        code = self._sources.code.get(item.node_id)
        definition = OpenedDefinition(
            node_id=item.node_id,
            kind=item.kind,
            name=item.name,
            file_path=item.file_path,
            span=span_of(item.record),
            # The code may have been too large to load.
            tokens=count_tokens(code) if code else item.estimated_tokens,
        )
        label = _label_tokens(item.name, item.file_path)
        file_tokens = self._file_tokens(item.file_path)
        container = self._reading.find_containing(definition)
        if container is not None:
            if self._reading.definitions.index(container) >= self._before:
                return ""
            if label > allowance:
                return None
            # Refers to where it was shown before, without repeating it.
            return self._reading.open_source(definition, "", file_tokens)

        if code and definition.tokens + label <= allowance:
            if not self._may_open(definition):
                return None
            header = self._class_header(item, allowance - definition.tokens - label)
            opened = self._reading.open_source(definition, code, file_tokens)
            return f"{header}\n{opened}" if header else opened
        if definition.tokens < MIN_PARTIAL_TOKENS or (whole_only and not item.lines):
            return None
        note = (
            f"{item.kind} {item.location} has {definition.tokens:,} tokens; only parts "
            "are shown here. Read it by name for the rest."
        )
        allowance -= count_tokens(note) + 1
        excerpts = self._open_parts(item, allowance)
        if not excerpts:
            return None
        allowance -= sum(count_tokens(excerpt) + 1 for excerpt in excerpts)
        header = self._class_header(item, allowance)
        return "\n".join(filter(None, [header, note, *excerpts]))

    def _class_header(self, item: Candidate, allowance: int) -> str:
        """Open the declaration of the class around a method, for its bases."""

        source = self._sources.classes.get((item.file_path, item.name.rpartition(".")[0]))
        if source is None or not source.lines or source.lines[0] is None:
            return ""
        if _WITHOUT_BASES.fullmatch(source.lines[0]):
            return ""
        end = source.start_line + min(header_length(source.lines), 6) - 1
        return self._open_lines(source, source.start_line, end, allowance)

    def _open_parts(self, item: Candidate, allowance: int) -> list[str]:
        """Open the start of a large definition and the code that matched."""

        source = self._sources.lines.get(id(item))
        if source is None or not source.lines or source.lines[0] is None:
            return []
        lines = source.lines
        head = min(header_length(lines), MAX_SIGNATURE_LINES)
        body = docstring_end(lines, head)
        label = _label_tokens(item.file_path) + 1
        if None not in lines and head < body < len(lines):
            # Without its documentation the code may fit after all.
            parts = [(0, head), (body, len(lines))]
            size = sum(count_tokens(_text(lines[start:end])) + label for start, end in parts)
            if size <= allowance:
                return self._open_ranges(source, parts, allowance)
        anchors = self._anchors(item, lines, head, body)
        return self._open_ranges(
            source, _fit(lines, head, body, anchors, allowance, label), allowance
        )

    def _anchors(
        self, item: Candidate, lines: list[str | None], head: int, body: int
    ) -> list[int]:
        """Return the lines to show, most useful first.

        Code goes before documentation, and a line that matches several queries
        before one that matches a single query.
        """

        own_name = item.name.rpartition(".")[2].lower()
        texts = {
            (term.query, text)
            for term in self._search.terms
            if term.query in item.signals
            and (text := (term.simple_name if term.is_name else term.text).lower()) != own_name
        }
        matches = {
            line - item.start_line: 1
            for line in item.lines
            if 0 <= line - item.start_line < len(lines)
        }
        for index, line in enumerate(lines):
            lowered = (line or "").lower()
            if count := len({query for query, text in texts if text in lowered}):
                matches[index] = count
        found = [index for index in matches if index >= head and lines[index] is not None]
        if found:
            return sorted(found, key=lambda index: (index < body, -matches[index], index))

        # Found by meaning: show where most words of the queries come together.
        wanted = set().union(*(words(self._search.queries[query]) for query in item.signals))
        wanted -= words(item.name)
        shared = [words(line or "") & wanted for line in lines]
        best, best_count = None, 0
        for start in range(body, len(lines), 4):
            count = len(set().union(*shared[start : start + 12]))
            if count > best_count:
                best, best_count = start + 6, count
        return [] if best is None else [min(best, len(lines) - 1)]

    # Classes and values

    def _open_class(self, item: Candidate, allowance: int) -> str | None:
        """Open a class whole, or its declaration, attributes and method names."""

        source = self._sources.classes.get((item.file_path, item.name))
        if source is None or not source.lines or source.lines[0] is None:
            return None
        start, lines = source.start_line, source.lines
        length = _class_length(source)
        if length is not None:
            whole = self._excerpt(source, start, start + length - 1)
            if whole is not None and self._reading.find_containing(whole):
                return ""
            if block := self._open_lines(source, start, start + length - 1, allowance):
                return block

        header = min(header_length(lines), MAX_SIGNATURE_LINES)
        body = docstring_end(lines, header)
        end = min(length or len(lines), body + MAX_CLASS_BODY_LINES)
        if item.members:
            end = max(header, min(end, item.members[0][1] - start))
        for index in range(body, end):
            # Overload signatures come before the first method that is stored.
            if _METHOD_START.match(lines[index] or ""):
                end = index
                break
        while end > body and (lines[end - 1] or "#").lstrip().startswith("#"):
            end -= 1
        budget = min(allowance, MAX_CLASS_TOKENS)
        # Documentation is shown only if there is room for all of it.
        parts = self._open_ranges(source, [(0, max(end, body))], budget)
        if not parts:
            parts = self._open_ranges(source, [(0, header)], budget)
            budget -= sum(count_tokens(part) + 1 for part in parts)
            while end > body:
                if attributes := self._open_ranges(source, [(body, end)], budget):
                    parts += attributes
                    break
                end = body + (end - body) // 2
        if item.members:
            used = sum(count_tokens(part) + 1 for part in parts)
            names = [f"{name}:{line}" for name, line in item.members]
            label = f"Methods of {item.name}, not opened, as name:line: "
            room = min(allowance - used, MAX_METHODS_TOKENS) - count_tokens(label) - 5
            if shown := within(names, room):
                more = len(names) - len(shown)
                parts.append(
                    label + ", ".join(shown) + (f" and {more} more" if more else "")
                )
        return "\n".join(parts) if parts else None

    def open_values(self) -> None:
        """Open the short values that the functions opened so far refer to."""

        opened = {
            item.node_id
            for item in self._search.candidates.values()
            if id(item) in self.opened and item.record is not None
        }
        budget = min(MAX_VALUES_TOKENS, self.remaining)
        for values in self._sources.values:
            if self._refused or not values.used_by & opened:
                continue
            source = values.lines
            unseen = [
                line
                for line in range(source.start_line, source.start_line + len(source.lines))
                if (excerpt := self._excerpt(source, line, line))
                and not self._reading.find_containing(excerpt)
            ]
            if not unseen:
                continue
            if block := self._open_lines(source, unseen[0], unseen[-1], budget):
                budget -= count_tokens(block) + 1
                self._add(block)

    def is_location_shown(self, record: dict[str, Any]) -> bool:
        """Tell whether all lines of a definition were given to the model."""

        return any(
            item.file_path == record["file_path"]
            and item.span.start[0] <= record["start_line"]
            and record["end_line"] <= item.span.end[0]
            for item in self._reading.definitions
        )


def _fit(
    lines: list[str | None],
    head: int,
    body: int,
    anchors: list[int],
    allowance: int,
    label: int,
) -> list[tuple[int, int]]:
    """Return the widest ranges around the head and best anchors that fit.

    Ranges are half-open indexes into ``lines``, in source order. Without
    anchors the code after the documentation is shown as far as it fits.
    """

    def widen(anchor: int, radius: int) -> tuple[int, int]:
        start = end = anchor
        first = body if anchor >= body else 0
        while start > first and anchor - start < radius and lines[start - 1] is not None:
            start -= 1
        while end < len(lines) and end - anchor <= radius and lines[end] is not None:
            end += 1
        return start, end

    def ranges(kept: list[int], radius: int) -> list[tuple[int, int]]:
        found = [(0, head)]
        for start, end in sorted(widen(anchor, radius) for anchor in kept):
            if start <= found[-1][1] + 1:
                found[-1] = found[-1][0], max(end, found[-1][1])
            else:
                found.append((start, end))
        return found

    # Lines close to each other are one place to look at.
    places: list[int] = []
    for anchor in anchors:
        if all(abs(anchor - place) > 6 for place in places):
            places.append(anchor)
    if not places and body < len(lines):
        places = [body]
    for count in range(min(len(places), MAX_PLACES), 0, -1):
        for radius in (40, 28, 20, 14, 10, 7, 5, 3, 1):
            found = ranges(places[:count], radius)
            size = sum(count_tokens(_text(lines[start:end])) + label for start, end in found)
            if size <= allowance:
                return found
    return []
