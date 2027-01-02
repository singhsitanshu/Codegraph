"""Trace indexed call paths for one repository without opening source."""

import json
import re
from collections import deque
from dataclasses import dataclass
from typing import Any

from app.agent import code_queries
from app.agent.search_text import TEST_PATHS


MAX_CALL_DEPTH = 6
MAX_ROOT_MATCHES = 8
MAX_FANOUT = 8
MAX_CALLS = 40
MAX_RENDERED_SIZE = 20_000


@dataclass
class CallGroup:
    caller_id: str
    calls: list[dict[str, Any]]
    ambiguous: list[str]
    fanout_limited: bool
    depth_limited: bool


def _location(definition: dict[str, Any]) -> str:
    path = definition["path"]
    if not path:
        return f"{definition['name']} (definition location unavailable)"
    line = definition["line"]
    location = f"{path}:{line}:{(definition['column'] or 0) + 1}" if line else path
    test = ", test" if re.fullmatch(TEST_PATHS, path) else ""
    return f"{definition['name']} ({location}{test})"


def _route(path: tuple[int, ...]) -> str:
    return " -> ".join(f"[{number}]" for number in path)


def _followable(call: dict[str, Any]) -> bool:
    return not (call["external"] or call["inferred"])


async def _traverse(
    repo_name: str, root_id: str, depth: int, include_tests: bool
) -> tuple[dict[str, tuple[int, ...]], list[CallGroup], bool]:
    # Expand each definition once, in breadth-first order. Its first path is
    # therefore a shortest path even when multiple branches reach it.
    paths = {root_id: (1,)}
    frontier = [root_id]
    groups = []
    remaining = MAX_CALLS
    for level in range(depth + 1):
        if not frontier:
            break
        at_boundary = level == depth
        records = await code_queries.fetch_call_path_frontier(
            repo_name, frontier, include_tests=include_tests, test_paths=TEST_PATHS,
            ambiguity_limit=MAX_FANOUT + 1, call_limit=1 if at_boundary else MAX_FANOUT + 1,
        )
        by_id = {record["id"]: record for record in records}
        next_frontier = []
        for caller_id in frontier:
            record = by_id.get(caller_id)
            if record is None:
                continue
            calls = record["calls"]
            eligible = [] if at_boundary else calls[:MAX_FANOUT]
            shown = eligible[:remaining]
            groups.append(
                CallGroup(
                    caller_id=caller_id,
                    calls=shown,
                    ambiguous=record["ambiguous"],
                    fanout_limited=len(calls) > MAX_FANOUT,
                    depth_limited=at_boundary and bool(calls),
                )
            )
            for call in shown:
                target_id = call["id"]
                if _followable(call) and target_id not in paths:
                    paths[target_id] = (*paths[caller_id], len(paths) + 1)
                    next_frontier.append(target_id)
            if len(shown) < len(eligible):
                return paths, groups, True
            remaining -= len(shown)
        frontier = next_frontier
    return paths, groups, False


def _return_path(
    adjacency: dict[int, list[int]], start: int, end: int
) -> tuple[int, ...]:
    """Find evidence of a cycle, including one spanning two discovery branches."""

    paths = deque([(start,)])
    visited = {start}
    while paths:
        path = paths.popleft()
        current = path[-1]
        if current == end:
            return path
        for target in adjacency.get(current, ()):
            if target not in visited:
                paths.append((*path, target))
                visited.add(target)
    return ()


def _format_group(
    group: CallGroup, paths: dict[str, tuple[int, ...]], adjacency: dict[int, list[int]]
) -> str:
    path = paths[group.caller_id]
    lines = []
    for call in group.calls:
        count = f", indexed call count {call['count']}" if call["count"] is not None else ""
        if call["external"]:
            lines.append(f"- {call['name']} (external or unresolved{count})")
            continue
        if call["inferred"]:
            lines.append(f"- {_location(call)} (file-scope inference, untraced)")
            continue
        target_path = paths[call["id"]]
        target = target_path[-1]
        resolution = (call["resolution"] or "resolution unavailable").replace("_", " ")
        note = ""
        if target_path[:-1] != path:
            cycle = _return_path(adjacency, target, path[-1])
            note = f", cycle {_route((*cycle, target))}" if cycle else ", shared definition"
        lines.append(f"- [{target}] {_location(call)} ({resolution}{count}{note})")
    if group.ambiguous:
        names = ", ".join(group.ambiguous[:MAX_FANOUT])
        more = " Additional names omitted." if len(group.ambiguous) > MAX_FANOUT else ""
        lines.append(f"- Ambiguous calls left untraced: {names}.{more}")
    if group.fanout_limited:
        lines.append(f"- Fanout limit: at most {MAX_FANOUT} outgoing calls retained per definition.")
    if group.depth_limited:
        lines.append("- Depth limit: additional indexed calls omitted here.")
    return "\n".join([f"Call path {_route(path)}:", *lines]) if lines else ""


def _render(header: str, sections: list[str]) -> str:
    """Cap the encoded result at a section boundary, with room for the notice."""

    notice = "Result size limit: additional evidence omitted."
    size = 2 + len(json.dumps(header)) + len(notice)
    if size > MAX_RENDERED_SIZE:
        return notice
    output = [header]
    for section in sections:
        size += 4 + len(json.dumps(section))
        if size > MAX_RENDERED_SIZE:
            output.append(notice)
            break
        if section:
            output.append(section)
    return "\n\n".join(output)


async def trace_callees(
    repo_name: str,
    name: str,
    *,
    depth: int,
    path: str | None = None,
    start_line: int | None = None,
    start_column: int | None = None,
    include_tests: bool = False,
) -> str:
    """Return bounded, static outgoing call paths with definition locations."""

    scope = "Test files included." if include_tests else "Test files excluded."
    roots = await code_queries.fetch_call_path_roots(
        repo_name, name, path=path, start_line=start_line, start_column=start_column,
        include_tests=include_tests, test_paths=TEST_PATHS, limit=MAX_ROOT_MATCHES + 1,
    )
    if not roots:
        return _render(
            f"No indexed function definition matches {name!r} in the requested scope. {scope}",
            [],
        )
    if len(roots) > 1:
        more = f" First {MAX_ROOT_MATCHES} matches shown." if len(roots) > MAX_ROOT_MATCHES else ""
        return _render(
            f"Ambiguous start {name!r}. {scope}{more} "
            "Use a qualified name or add path, start_line and, if needed, start_column.",
            [f"- {_location(root)}" for root in roots[:MAX_ROOT_MATCHES]],
        )

    root = roots[0]
    paths, groups, limited = await _traverse(repo_name, root["id"], depth, include_tests)
    adjacency = {
        paths[group.caller_id][-1]: [
            paths[call["id"]][-1] for call in group.calls if _followable(call)
        ]
        for group in groups
    }
    header = (
        f"Indexed outgoing call paths from [1] {_location(root)} (up to {depth} hops). "
        f"{scope}\nLocations mark definitions. Use read to verify call sites and behavior. "
        "Dynamic dispatch, callbacks and runtime order may require source evidence."
    )
    if limited:
        header += f"\nTotal call limit: only {MAX_CALLS} outgoing calls shown across this trace."
    sections = [_format_group(group, paths, adjacency) for group in groups]
    return _render(header, sections if any(sections) else ["No outgoing calls indexed in scope."])
