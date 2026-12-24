"""The hard limit on how much stored source one question may show the model.

The limit grows with the files a question has opened functions from, so a
question about one small file stays cheap and a wide one can read more:

    limit = min(16,000, 4,000 + stored function tokens in those files / 2)

Token counts come from app.tokens, whose encoding only approximates Claude's
tokenizer.
"""

from dataclasses import dataclass, field
from typing import Any, NamedTuple


BASE_TOKEN_LIMIT = 4_000
MAX_TOKEN_LIMIT = 16_000
CHARACTERS_PER_TOKEN = 4


class Span(NamedTuple):
    """Where a definition starts and ends in its file, as (line, column) pairs."""

    start: tuple[int, int]
    end: tuple[int, int]

    def encloses(self, other: "Span") -> bool:
        return self != other and self.start <= other.start and other.end <= self.end


@dataclass(frozen=True, slots=True)
class OpenedFunction:
    """One function whose source was given to the model."""

    node_id: str
    name: str
    file_path: str
    span: Span
    tokens: int

    def encloses(self, other: "OpenedFunction") -> bool:
        return self.file_path == other.file_path and self.span.encloses(other.span)

    def as_dict(self) -> dict[str, Any]:
        """Serialize the function for the chat API response."""

        return {
            "node_id": self.node_id,
            "name": self.name,
            "file_path": self.file_path,
            "start_line": self.span.start[0],
            "end_line": self.span.end[0],
            "tokens": self.tokens,
        }


def estimate_file_tokens(functions: list[tuple[Span, int]]) -> int:
    """Estimate a file's function code from each function's span and characters.

    Functions inside another one are part of its code, so they are left out.
    Counting exactly would mean loading all of the file's code.
    """

    characters = 0
    outermost: Span | None = None
    # Outer functions sort before the ones they enclose.
    for span, size in sorted(
        functions, key=lambda item: (item[0].start, [-part for part in item[0].end])
    ):
        if outermost is not None and outermost.encloses(span):
            continue
        outermost = span
        characters += size
    return characters // CHARACTERS_PER_TOKEN


@dataclass(slots=True)
class SourceReading:
    """What one question has opened. Create a new one per question."""

    functions: list[OpenedFunction] = field(default_factory=list)
    limit_reached: bool = False
    turn_limit_reached: bool = False
    file_tokens: dict[str, int] = field(default_factory=dict)
    """Estimated function tokens of each file a function was opened from."""

    @property
    def tokens_used(self) -> int:
        return sum(function.tokens for function in self.functions)

    @property
    def token_limit(self) -> int:
        return _token_limit(self.functions, self.file_tokens)

    def find_containing(self, function: OpenedFunction) -> OpenedFunction | None:
        """Return the opened function that already shows this one's code."""

        return next(
            (
                opened
                for opened in self.functions
                if opened.node_id == function.node_id or opened.encloses(function)
            ),
            None,
        )

    def limit_with(self, function: OpenedFunction, file_tokens: int) -> int:
        """Return the limit that applies while reading ``function``."""

        return _token_limit(
            [*self.functions, function],
            self.file_tokens | {function.file_path: file_tokens},
        )

    def try_open(self, function: OpenedFunction, file_tokens: int) -> bool:
        """Charge ``function`` if all of it fits; otherwise record the refusal.

        A refused function does not count its file towards the limit. The agent
        runs the tool calls of one turn concurrently, so this stays synchronous:
        no other read can run between the check and the charge.
        """

        if self.tokens_used + function.tokens > self.limit_with(function, file_tokens):
            self.limit_reached = True
            return False
        self.functions.append(function)
        self.file_tokens[function.file_path] = file_tokens
        return True

    def as_dict(self) -> dict[str, Any]:
        """Serialize what was read for the chat API response."""

        return {
            "functions": [function.as_dict() for function in self.functions],
            "tokens_used": self.tokens_used,
            "token_limit": self.token_limit,
            "limit_reached": self.limit_reached,
            "turn_limit_reached": self.turn_limit_reached,
        }


def _token_limit(functions: list[OpenedFunction], file_tokens: dict[str, int]) -> int:
    """Apply the limit rule to the files of ``functions``.

    A file counts for at least the tokens read from it. The character estimate
    can be too low for dense code, and a small scope must stay fully readable.
    """

    read_tokens = dict.fromkeys(file_tokens, 0)
    for function in functions:
        if not any(other.encloses(function) for other in functions):
            read_tokens[function.file_path] += function.tokens
    scope = sum(max(file_tokens[path], read_tokens[path]) for path in file_tokens)
    return min(MAX_TOKEN_LIMIT, BASE_TOKEN_LIMIT + scope // 2)
