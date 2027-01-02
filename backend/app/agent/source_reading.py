"""The hard limit on how much stored source one question may show the model.

The limit grows with the files a question has read from, so a question about
one small file stays cheap and a wide one can read more:

    limit = min(question ceiling, 4,000 + stored tokens in those files / 2)

Broad and flow questions can use a configured ceiling above 16,000. A single
file can contribute at most enough scope to reach the default ceiling.

A definition is a function, a constant or a class attribute. An excerpt is a
range of whole lines from a file, and is charged in the same way.
Token counts come from app.tokens, whose encoding only approximates Claude's
tokenizer.
"""

import re
from dataclasses import dataclass, field
from pathlib import PurePosixPath
from typing import Any, NamedTuple

from app.config import DEFAULT_SOURCE_TOKEN_LIMIT, MAX_SOURCE_TOKEN_LIMIT
from app.tokens import count_tokens


BASE_TOKEN_LIMIT = 4_000
MAX_TOKEN_LIMIT = DEFAULT_SOURCE_TOKEN_LIMIT
CHARACTERS_PER_TOKEN = 4
_MAX_FILE_SCOPE = 2 * (MAX_TOKEN_LIMIT - BASE_TOKEN_LIMIT)

_WIDE_QUESTION = re.compile(
    r"\b(?:trace (?:how|what happens|the (?:path|flow|lifecycle))|"
    r"step[- ]by[- ]step|end[- ]to[- ]end|"
    r"(?:explain|describe) (?:the )?(?:overall )?architecture|"
    r"(?:system|repository|codebase) architecture|architecture overview|"
    r"across (?:multiple|several|the) (?:files|modules|components)|cover both)\b"
    r"|(?:^|[.!?]\s+)how\b[^.!?]+\band how\b",
    re.IGNORECASE,
)


class Span(NamedTuple):
    """Where a definition starts and ends in its file, as (line, column) pairs.

    Lines count from 1. Columns count UTF-8 bytes from 0, as Tree-sitter does.
    Constants bound by one statement have the same span and the same code.
    """

    start: tuple[int, int]
    end: tuple[int, int]

    def contains(self, other: "Span") -> bool:
        return self.start <= other.start and other.end <= self.end


@dataclass(frozen=True, slots=True)
class OpenedDefinition:
    """One definition or file excerpt whose source was given to the model."""

    node_id: str
    """The definition's node, or the File node of an excerpt. Not unique:
    several excerpts can come from one file."""
    kind: str
    """``"function"``, ``"constant"``, ``"class attribute"`` or ``"excerpt"``."""
    name: str
    file_path: str
    span: Span
    tokens: int

    @property
    def location(self) -> str:
        return f"{self.file_path}:{self.span.start[0]}-{self.span.end[0]}"

    def contains(self, other: "OpenedDefinition") -> bool:
        return self.file_path == other.file_path and self.span.contains(other.span)

    def as_dict(self) -> dict[str, Any]:
        """Serialize the definition for the chat API response."""

        return {
            "node_id": self.node_id,
            "kind": self.kind,
            "name": self.name,
            "file_path": self.file_path,
            "start_line": self.span.start[0],
            "end_line": self.span.end[0],
            "tokens": self.tokens,
        }


def estimate_file_tokens(definitions: list[tuple[Span, int]]) -> int:
    """Estimate a file's stored code from each definition's span and characters.

    Definitions inside another one, or sharing its code, are left out.
    Counting exactly would mean loading all of the file's code.
    """

    characters = 0
    outermost: Span | None = None
    # Outer definitions sort before the ones they enclose.
    for span, size in sorted(
        definitions, key=lambda item: (item[0].start, [-part for part in item[0].end])
    ):
        if outermost is not None and outermost.contains(span):
            continue
        outermost = span
        characters += size
    return characters // CHARACTERS_PER_TOKEN


@dataclass(slots=True)
class SourceReading:
    """What one question has opened. Create a new one per question."""

    definitions: list[OpenedDefinition] = field(default_factory=list)
    limit_reached: bool = False
    turn_limit_reached: bool = False
    file_tokens: dict[str, int] = field(default_factory=dict)
    """Estimated stored tokens of each file that was read from."""
    max_token_limit: int = field(default=MAX_TOKEN_LIMIT, kw_only=True)

    def __post_init__(self) -> None:
        if not MAX_TOKEN_LIMIT <= self.max_token_limit <= MAX_SOURCE_TOKEN_LIMIT:
            raise ValueError("Source token ceiling is outside the supported range")

    @classmethod
    def for_question(cls, message: str, max_token_limit: int) -> "SourceReading":
        """Pick the ceiling once, from the question the user submitted."""

        if max_token_limit > MAX_TOKEN_LIMIT and not _WIDE_QUESTION.search(message.strip()):
            max_token_limit = MAX_TOKEN_LIMIT
        return cls(max_token_limit=max_token_limit)

    @property
    def tokens_used(self) -> int:
        return sum(definition.tokens for definition in self.definitions)

    @property
    def token_limit(self) -> int:
        return _token_limit(self.definitions, self.file_tokens, self.max_token_limit)

    def find_containing(self, definition: OpenedDefinition) -> OpenedDefinition | None:
        """Return the opened definition that already shows this one's code."""

        return next(
            (
                opened
                for opened in self.definitions
                if opened.contains(definition)
            ),
            None,
        )

    def limit_with(self, definition: OpenedDefinition, file_tokens: int) -> int:
        """Return the limit that applies while reading ``definition``."""

        return _token_limit(
            [*self.definitions, definition],
            self.file_tokens
            | {definition.file_path: self._largest_estimate(definition, file_tokens)},
            self.max_token_limit,
        )

    def _largest_estimate(self, definition: OpenedDefinition, file_tokens: int) -> int:
        """Keep the limit from shrinking when reads estimate one file differently."""

        return max(file_tokens, self.file_tokens.get(definition.file_path, 0))

    def try_open(self, definition: OpenedDefinition, file_tokens: int) -> bool:
        """Charge ``definition`` if all of it fits; otherwise record the refusal.

        A refused definition does not count its file towards the limit. The agent
        runs the tool calls of one turn concurrently, so this stays synchronous:
        no other read can run between the check and the charge.
        """

        if self.tokens_used + definition.tokens > self.limit_with(definition, file_tokens):
            self.limit_reached = True
            return False
        self.file_tokens[definition.file_path] = self._largest_estimate(
            definition, file_tokens
        )
        self.definitions.append(definition)
        return True

    def open_source(
        self,
        definition: OpenedDefinition,
        code: str,
        file_tokens: int,
        extent: str = "complete",
    ) -> str:
        """Charge ``definition`` and return its code for the model, or say why not.

        ``[ref N]`` is its position in ``definitions``, so it never changes.
        Code that was already shown is referred to instead of repeated.
        """

        label = definition.location
        if definition.kind != "excerpt":
            label = f"{definition.kind} {definition.name} ({label})"
        if container := self.find_containing(definition):
            reference = self.definitions.index(container) + 1
            return f"{label} is already shown in [ref {reference}] ({container.location})."
        if not self.try_open(definition, file_tokens):
            remaining = self.limit_with(definition, file_tokens) - self.tokens_used
            return (
                f"Source limit reached: {label} was not opened. It has "
                f"{definition.tokens:,} tokens and {max(0, remaining):,} remain for it; "
                "a smaller read may fit. Say in your answer that the source limit was "
                "reached and that you did not read this."
            )
        # The line count shows where the code ends, whatever the code contains.
        return (
            f"[ref {len(self.definitions)}] {label}, {extent}. The next "
            f"{code.count('\n') + 1} lines are repository code:\n{code}"
        )

    def open_excerpt(
        self,
        *,
        node_id: str,
        file_path: str,
        start_line: int,
        end_line: int,
        code: str,
        file_tokens: int = 0,
        file_lines: int | None = None,
    ) -> str:
        """Open lines of a file, and return them as ``open_source`` does.

        ``code`` holds the whole lines from ``start_line`` to ``end_line``,
        both included. ``node_id`` is the File node. Pass the size of the file,
        if known, to let it raise the limit and to tell the model how much is
        left to read.
        """

        lines = code.split("\n")[: end_line - start_line + 1]
        # Never record lines the model was not given.
        end_line = start_line + len(lines) - 1
        code = "\n".join(lines)
        if not code.strip():
            return f"{file_path}:{start_line}-{end_line} has no code."
        extent = "partial file"
        if file_lines is not None:
            whole = start_line == 1 and end_line >= file_lines
            extent = "whole file" if whole else f"partial file of {file_lines} lines"
        first = lines[0]
        indentation = len(first) - len(first.lstrip())
        return self.open_source(
            OpenedDefinition(
                node_id=node_id,
                kind="excerpt",
                name=f"{PurePosixPath(file_path).name}:{start_line}-{end_line}",
                file_path=file_path,
                # Without the indentation, a definition that starts on the first
                # line is seen to hold the same code.
                span=Span(
                    start=(start_line, indentation),
                    end=(end_line, len(lines[-1].rstrip().encode())),
                ),
                tokens=count_tokens(code),
            ),
            code,
            file_tokens,
            extent,
        )

    def as_dict(self) -> dict[str, Any]:
        """Serialize what was read for the chat API response."""

        return {
            "definitions": [definition.as_dict() for definition in self.definitions],
            "tokens_used": self.tokens_used,
            "token_limit": self.token_limit,
            "limit_reached": self.limit_reached,
            "turn_limit_reached": self.turn_limit_reached,
        }


def _token_limit(
    definitions: list[OpenedDefinition], file_tokens: dict[str, int], max_token_limit: int
) -> int:
    """Apply the limit rule to the files of ``definitions``.

    The tokens already read from a file can raise its estimate up to the file
    scope cap. The character estimate alone can be too low for dense code.
    """

    read_tokens = dict.fromkeys(file_tokens, 0)
    for definition in definitions:
        if not any(
            other is not definition and other.contains(definition)
            for other in definitions
        ):
            read_tokens[definition.file_path] += definition.tokens
    scope = sum(
        min(_MAX_FILE_SCOPE, max(estimate, read_tokens[path]))
        for path, estimate in file_tokens.items()
    )
    return min(max_token_limit, BASE_TOKEN_LIMIT + scope // 2)
