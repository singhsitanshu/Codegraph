"""Open exact definitions and line ranges for the code agent's ``read`` tool."""

from collections.abc import Callable
from dataclasses import dataclass
from typing import Annotated, Any, Self

from pydantic import (
    BaseModel,
    Field,
    SerializeAsAny,
    StringConstraints,
    ValidationError,
    WrapValidator,
    model_validator,
)

from app.agent import code_queries
from app.agent.source_reading import (
    CHARACTERS_PER_TOKEN,
    MAX_TOKEN_LIMIT,
    OpenedDefinition,
    SourceReading,
    Span,
    estimate_file_tokens,
)
from app.tokens import count_tokens


MAX_LISTED_MATCHES = 20
DEFAULT_RANGE_LINES = 200
# o200k_base and cl100k_base tokens encode at most 128 bytes. Above this
# character count the range cannot fit, even if every token were that long.
MAX_RANGE_CHARACTERS = 128 * MAX_TOKEN_LIMIT

# Lines are split where the parser splits them, at "\n" only, so they match the
# line numbers stored on definitions. Only the requested lines are returned.
FILE_RANGES_QUERY = """
UNWIND range(0, size($requests) - 1) AS request_index
WITH $requests[request_index].file_path AS path, collect(request_index) AS indices
MATCH (file:File {path: path, repo_name: $repo_name})
WITH indices, file,
     split(coalesce(file.source_text, ''), '\\n') AS lines
UNWIND indices AS request_index
WITH request_index, file, lines, $requests[request_index] AS request
WITH request_index, file, lines,
     lines[(request.start_line - 1)..request.end_line] AS excerpt
RETURN request_index,
       elementId(file) AS node_id,
       file.source_text IS NOT NULL AS has_source,
       size(coalesce(file.source_text, '')) AS characters,
       size(lines) - CASE WHEN lines[-1] = '' THEN 1 ELSE 0 END AS line_count,
       CASE WHEN reduce(n = -1, line IN excerpt | n + 1 + size(line)) > $max_chars + 1
            THEN null ELSE excerpt END AS lines
ORDER BY request_index
"""

ToolText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
LineNumber = Annotated[int, Field(ge=1, le=2**31 - 1)]


@dataclass(frozen=True, slots=True)
class InvalidRequest:
    """A request that cannot be looked up, with the reason."""

    reason: str


def validate_request(value: Any, validate: Callable[[Any], Any]) -> Any:
    """Keep an invalid request as a value, so it does not fail its whole batch."""

    try:
        return validate(value)
    except ValidationError as exc:
        error = exc.errors()[0]
        location = ".".join(str(part) for part in error["loc"])
        return InvalidRequest(": ".join(filter(None, [location, error["msg"]])))


class ReadRequest(BaseModel):
    """A definition by `name`, or lines of the file at `path`."""

    name: ToolText | None = Field(None, description="Exact simple or qualified name")
    path: ToolText | None = None
    start_line: LineNumber | None = None
    end_line: LineNumber | None = Field(None, description="Inclusive; not with name")

    @model_validator(mode="after")
    def _check_combination(self) -> Self:
        if self.name is None and self.path is None:
            raise ValueError("give a name or a path")
        if self.name is not None and self.end_line is not None:
            raise ValueError("a definition is read whole; omit end_line or name")
        if self.end_line is not None and self.end_line < (self.start_line or 1):
            raise ValueError("end_line is before start_line")
        return self


ReadRequests = Annotated[
    list[Annotated[SerializeAsAny[ReadRequest], WrapValidator(validate_request)]],
    Field(min_length=1, max_length=40),
]


def describe_location(record: dict[str, Any]) -> str:
    """Return a definition's kind, name and lines, without its signature."""

    return (
        f"{record['kind']} {record['name']} "
        f"({record['file_path']}:{record['start_line']}-{record['end_line']})"
    )


async def fetch_file_ranges(
    repo_name: str,
    requests: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Return the lines of each ``file_path``, ``start_line`` and ``end_line``.

    Rows carry the ``request_index`` they answer; an unknown file has no row.
    """

    return await code_queries._read_records(
        FILE_RANGES_QUERY,
        repo_name=repo_name,
        requests=requests,
        max_chars=MAX_RANGE_CHARACTERS,
    )


def _span(record: dict[str, Any]) -> Span:
    return Span(
        start=(record["start_line"], record["start_column"]),
        end=(record["end_line"], record["end_column"]),
    )


def _open_definition(
    request: ReadRequest,
    records: list[dict[str, Any]],
    file_definitions: dict[str, list[tuple[Span, int]]],
    source_reading: SourceReading,
) -> str:
    if not records:
        return (
            f"No stored definition matches {request.name} with these arguments. "
            "Search for its exact name, path and start line."
        )
    if len(records) > 1:
        lines = [
            f"Several definitions match {request.name}; none was opened. Ask again "
            "with the qualified name, path and start_line of one:",
            *(
                f"- {describe_location(record)}"
                for record in records[:MAX_LISTED_MATCHES]
            ),
        ]
        if len(records) > MAX_LISTED_MATCHES:
            lines.append("More exist.")
        return "\n".join(lines)
    record = records[0]
    if not record["code"]:
        return f"No source code is stored for {describe_location(record)}."
    return source_reading.open_source(
        OpenedDefinition(
            node_id=record["node_id"],
            kind=record["kind"],
            name=record["name"],
            file_path=record["file_path"],
            span=_span(record),
            tokens=count_tokens(record["code"]),
        ),
        record["code"],
        estimate_file_tokens(file_definitions[record["file_path"]]),
    )


def _open_range(
    file_range: dict[str, Any],
    record: dict[str, Any] | None,
    source_reading: SourceReading,
) -> str:
    path, start_line = file_range["file_path"], file_range["start_line"]
    if record is None:
        return f"No stored file has the path {path}. Search for its exact path."
    if not record["has_source"]:
        return f"The text of {path} is not stored; only its definitions can be read."
    if start_line > record["line_count"]:
        return f"{path} has {record['line_count']} lines; none from {start_line} on."
    end_line = min(file_range["end_line"], record["line_count"])
    for ref, opened in enumerate(source_reading.definitions, 1):
        if (
            opened.kind == "excerpt"
            and opened.file_path == path
            and opened.span.start[0] <= start_line
            and end_line <= opened.span.end[0]
        ):
            return (
                f"{path}:{start_line}-{end_line} is already shown in "
                f"[ref {ref}] ({opened.location})."
            )
    if record["lines"] is None:
        source_reading.limit_reached = True
        return (
            f"Source limit reached: {path}:{start_line}-{end_line} was not opened. "
            "Ask for fewer lines."
        )
    return source_reading.open_excerpt(
        node_id=record["node_id"],
        file_path=path,
        start_line=start_line,
        end_line=end_line,
        code="\n".join(record["lines"]),
        file_tokens=record["characters"] // CHARACTERS_PER_TOKEN,
        file_lines=record["line_count"],
    )


async def read_source(
    repo_name: str,
    requests: list[ReadRequest | InvalidRequest],
    source_reading: SourceReading,
) -> str:
    """Open each request in order, and report on each one separately."""

    valid = [request for request in requests if isinstance(request, ReadRequest)]
    names = [request for request in valid if request.name is not None]
    ranges = [
        {
            "file_path": request.path,
            "start_line": (start_line := request.start_line or 1),
            "end_line": request.end_line or start_line + DEFAULT_RANGE_LINES - 1,
        }
        for request in valid
        if request.name is None
    ]

    matches: list[list[dict[str, Any]]] = [[] for _ in names]
    file_definitions: dict[str, list[tuple[Span, int]]] = {}
    if names:
        for record in await code_queries.fetch_definition_sources(
            repo_name,
            [
                {
                    "name": request.name,
                    "file_path": request.path,
                    "start_line": request.start_line,
                }
                for request in names
            ],
            limit=MAX_LISTED_MATCHES + 1,
        ):
            matches[record["request_index"]].append(record)
        file_definitions = {
            records[0]["file_path"]: [] for records in matches if len(records) == 1
        }
    if file_definitions:
        for record in await code_queries.fetch_definition_sizes(
            repo_name, list(file_definitions)
        ):
            file_definitions[record["file_path"]].append(
                (_span(record), record["characters"])
            )
    # Identical ranges share a database result, but each gets its own report.
    range_keys = [(r["file_path"], r["start_line"], r["end_line"]) for r in ranges]
    unique_ranges = dict(zip(range_keys, ranges, strict=True))
    keys = list(unique_ranges)
    files = (
        {
            keys[record["request_index"]]: record
            for record in await fetch_file_ranges(repo_name, list(unique_ranges.values()))
        }
        if ranges
        else {}
    )

    # Nothing below awaits, so concurrent batches cannot interleave here.
    remaining_matches = iter(matches)
    remaining_ranges = iter(enumerate(ranges))
    reports = []
    for position, request in enumerate(requests, start=1):
        if isinstance(request, InvalidRequest):
            reports.append(f"Request {position} is invalid: {request.reason}.")
        elif request.name is not None:
            reports.append(
                _open_definition(
                    request, next(remaining_matches), file_definitions, source_reading
                )
            )
        else:
            index, file_range = next(remaining_ranges)
            reports.append(
                _open_range(file_range, files.get(range_keys[index]), source_reading)
            )
    return "\n\n".join(reports)
