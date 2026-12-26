"""Answer structure questions for the code agent's ``relations`` tool."""

from typing import Any, Literal

from app.agent import code_queries
from app.agent.file_reads import describe_location


RelationKind = Literal[
    "callers", "callees", "file", "names", "files", "external", "architecture"
]
NEEDED_TARGETS = {
    "callers": "a function name",
    "callees": "a function name",
    "file": "a file path",
    "names": "part of a name",
}

MAX_ROWS = 200
MAX_MATCHES = 20
# CALLERS_QUERY returns no more rows than this.
MAX_CALLERS = 100


def _bounded(lines: list[str], limit: int, advice: str) -> list[str]:
    if len(lines) <= limit:
        return lines
    return [*lines[:limit], f"Only the first {limit} are shown; {advice}."]


def _place(name: str, file_path: str | None, is_external: bool) -> str:
    return f"{name} ({'external' if is_external else file_path or 'unknown file'})"


async def _callers(repo_name: str, name: str) -> str:
    records = await code_queries.fetch_callers(repo_name, name)
    possible = await code_queries.fetch_possible_callers(
        repo_name,
        # Unresolved calls are stored by simple name.
        name.rpartition(".")[2],
        limit=MAX_MATCHES + 1,
    )

    callers_by_target: dict[str, list[str]] = {}
    for record in records:
        target = _place(
            record["target"], record["target_file"], record["target_is_external"]
        )
        callers_by_target.setdefault(target, []).append(
            f"- {record['caller']} ({', '.join(record['file_paths'])})"
        )
    lines = [] if records else [f"No confirmed callers of {name} are stored."]
    for target, callers in callers_by_target.items():
        lines += [f"Callers of {target}:", *callers]
    if len(records) >= MAX_CALLERS:
        lines.append(f"Only the first {MAX_CALLERS} are shown; more may exist.")
    if possible:
        lines += [
            "Possible callers, unconfirmed (calls to this name that match no single "
            "definition):",
            *_bounded(
                [
                    f"- {record['caller']} ({record['file_path']}:{record['start_line']})"
                    for record in possible
                ],
                MAX_MATCHES,
                "more exist",
            ),
        ]
    return "\n".join(lines)


async def _callees(repo_name: str, name: str) -> str:
    records = await code_queries.fetch_outgoing_dependencies(repo_name, name)
    if not records:
        return f"No calls made by {name} are stored."

    # Several definitions can share this name; keep their calls apart.
    callees_by_caller: dict[str, list[str]] = {}
    for record in records[:MAX_ROWS]:
        path = record["caller_file"]
        if path and record.get("caller_line") is not None:
            path += f":{record['caller_line']}:{(record.get('caller_column') or 0) + 1}"
        caller = _place(record["caller_name"], path, False)
        callees_by_caller.setdefault(caller, []).append(
            f"- {_place(record['target_name'], record['target_file'], record['is_external'])}"
        )
    lines = []
    for caller, callees in callees_by_caller.items():
        lines += [f"{caller} calls:", *callees]
    if len(records) > MAX_ROWS:
        lines.append(f"Only the first {MAX_ROWS} are shown; use a qualified name.")
    return "\n".join(lines)


async def _definitions_in_file(repo_name: str, file_path: str) -> str:
    records = await code_queries.fetch_definitions_in_file(
        repo_name, file_path, limit=MAX_ROWS + 1
    )
    if not records:
        return f"No definitions are stored for {file_path}."
    lines = [f"Definitions in {file_path}, as name:start line"]
    for kind, title in (
        ("function", "Functions"),
        ("constant", "Constants"),
        ("class attribute", "Class attributes"),
    ):
        names = [
            f"{record['name']}:{record['start_line']}"
            for record in records
            if record["kind"] == kind
        ]
        if names:
            more = "; more exist, find them by name" if len(names) > MAX_ROWS else ""
            lines.append(f"{title}: {', '.join(names[:MAX_ROWS])}{more}")
    return "\n".join(lines)


async def _names(repo_name: str, name: str) -> str:
    # One extra row of a kind shows whether there are more matches.
    records = await code_queries.find_definitions_by_name(
        repo_name, name, limit=MAX_MATCHES + 1
    )
    if not records:
        return f'No stored definition matches "{name}".'
    lines = [f'Definitions matching "{name}":']
    for title, is_function in (("functions", True), ("variables", False)):
        lines += _bounded(
            [
                f"- {describe_location(record)}"
                for record in records
                if (record["kind"] == "function") is is_function
            ],
            MAX_MATCHES,
            f"more {title} match, use a longer name",
        )
    return "\n".join(lines)


def _filtered(
    title: str, records: list[dict[str, Any]], key: str, part: str | None
) -> str:
    """List the values of one column containing ``part``, ignoring case."""

    matches = [
        record[key]
        for record in records
        if record[key] and (part or "").casefold() in record[key].casefold()
    ]
    if part is not None:
        title = f'{title} matching "{part}"'
    if not matches:
        return f"{title}: none stored."
    return "\n".join(
        [f"{title}:", *_bounded(matches, MAX_ROWS, "narrow the list with target")]
    )


async def _architecture(repo_name: str) -> str:
    records = await code_queries.fetch_architectural_subsystems(repo_name)
    if not records:
        return "No architecture summary is stored."
    modules = [
        f"- {record['module_title'] or 'Unlabeled module'} "
        f"({record['function_count']} functions): "
        f"{record['module_description'] or 'no description'}"
        for record in records
    ]
    return "\n".join(
        [
            "Modules, largest first. These summaries are not evidence of how the "
            "code behaves:",
            *_bounded(modules, MAX_ROWS, "the rest are smaller"),
        ]
    )


async def describe_relations(
    repo_name: str,
    kind: RelationKind,
    target: str | None = None,
) -> str:
    """Return one kind of structure from a repository's graph, without code."""

    if target is None and kind in NEEDED_TARGETS:
        return f"{kind} needs {NEEDED_TARGETS[kind]} as target."
    match kind:
        case "callers":
            return await _callers(repo_name, target)
        case "callees":
            return await _callees(repo_name, target)
        case "file":
            return await _definitions_in_file(repo_name, target)
        case "names":
            return await _names(repo_name, target)
        case "files":
            files = await code_queries.fetch_file_paths(repo_name)
            return _filtered("Files", files, "file_path", target)
        case "external":
            functions = await code_queries.fetch_external_functions(repo_name)
            return _filtered(
                "External functions called", functions, "function_name", target
            )
        case "architecture":
            return await _architecture(repo_name)
