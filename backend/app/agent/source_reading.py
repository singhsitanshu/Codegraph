"""The hard limit on how much stored source one question may show the model.

The limit grows with the files a question has opened definitions from, so a
question about one small file stays cheap and a wide one can read more:

    limit = min(16,000, 4,000 + stored definition tokens in those files / 2)

A definition is a function, a constant or a class attribute.
Token counts come from app.tokens, whose encoding only approximates Claude's
tokenizer.
"""

from dataclasses import dataclass, field
from typing import Any, NamedTuple


BASE_TOKEN_LIMIT = 4_000
MAX_TOKEN_LIMIT = 16_000
CHARACTERS_PER_TOKEN = 4


class Span(NamedTuple):
    """Where a definition starts and ends in its file, as (line, column) pairs.

    Constants bound by one statement have the same span and the same code.
    """

    start: tuple[int, int]
    end: tuple[int, int]

    def contains(self, other: "Span") -> bool:
        return self.start <= other.start and other.end <= self.end


@dataclass(frozen=True, slots=True)
class OpenedDefinition:
    """One definition whose source was given to the model."""

    node_id: str
    kind: str
    """``"function"``, ``"constant"`` or ``"class attribute"``."""
    name: str
    file_path: str
    span: Span
    tokens: int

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
    """Estimated definition tokens of each file a definition was opened from."""

    @property
    def tokens_used(self) -> int:
        return sum(definition.tokens for definition in self.definitions)

    @property
    def token_limit(self) -> int:
        return _token_limit(self.definitions, self.file_tokens)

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
            self.file_tokens | {definition.file_path: file_tokens},
        )

    def try_open(self, definition: OpenedDefinition, file_tokens: int) -> bool:
        """Charge ``definition`` if all of it fits; otherwise record the refusal.

        A refused definition does not count its file towards the limit. The agent
        runs the tool calls of one turn concurrently, so this stays synchronous:
        no other read can run between the check and the charge.
        """

        if self.tokens_used + definition.tokens > self.limit_with(definition, file_tokens):
            self.limit_reached = True
            return False
        self.definitions.append(definition)
        self.file_tokens[definition.file_path] = file_tokens
        return True

    def as_dict(self) -> dict[str, Any]:
        """Serialize what was read for the chat API response."""

        return {
            "definitions": [definition.as_dict() for definition in self.definitions],
            "tokens_used": self.tokens_used,
            "token_limit": self.token_limit,
            "limit_reached": self.limit_reached,
            "turn_limit_reached": self.turn_limit_reached,
        }


def _token_limit(definitions: list[OpenedDefinition], file_tokens: dict[str, int]) -> int:
    """Apply the limit rule to the files of ``definitions``.

    A file counts for at least the tokens read from it. The character estimate
    can be too low for dense code, and a small scope must stay fully readable.
    """

    read_tokens = dict.fromkeys(file_tokens, 0)
    for definition in definitions:
        if not any(
            other is not definition and other.contains(definition)
            for other in definitions
        ):
            read_tokens[definition.file_path] += definition.tokens
    scope = sum(max(file_tokens[path], read_tokens[path]) for path in file_tokens)
    return min(MAX_TOKEN_LIMIT, BASE_TOKEN_LIMIT + scope // 2)
