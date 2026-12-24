"""The hard limit on how much stored source one question may show the model."""

from dataclasses import asdict, dataclass, field
from typing import Any


# Counted with app.tokens, whose encoding only approximates Claude's tokenizer.
SOURCE_TOKEN_LIMIT = 8_000


@dataclass(frozen=True, slots=True)
class OpenedFunction:
    """One function whose source was given to the model."""

    node_id: str
    name: str
    file_path: str
    start_line: int
    end_line: int
    tokens: int


@dataclass(slots=True)
class SourceReading:
    """The functions opened for one question. Create a new one per question."""

    functions: list[OpenedFunction] = field(default_factory=list)
    limit_reached: bool = False

    @property
    def tokens_used(self) -> int:
        return sum(function.tokens for function in self.functions)

    @property
    def tokens_remaining(self) -> int:
        return SOURCE_TOKEN_LIMIT - self.tokens_used

    def has_opened(self, node_id: str) -> bool:
        return any(function.node_id == node_id for function in self.functions)

    def try_open(self, function: OpenedFunction) -> bool:
        """Charge ``function`` if all of it fits; otherwise record the refusal.

        The agent runs the tool calls of one turn concurrently. This stays
        synchronous so no other read can run between the check and the charge.
        """

        if function.tokens > self.tokens_remaining:
            self.limit_reached = True
            return False
        self.functions.append(function)
        return True

    def as_dict(self) -> dict[str, Any]:
        """Serialize what was read for the chat API response."""

        return {
            "functions": [asdict(function) for function in self.functions],
            "tokens_used": self.tokens_used,
            "token_limit": SOURCE_TOKEN_LIMIT,
            "limit_reached": self.limit_reached,
        }
