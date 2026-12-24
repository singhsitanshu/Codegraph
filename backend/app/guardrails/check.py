"""Decide which imports break the rules, and which of those a change introduced."""

from __future__ import annotations

import posixpath
from collections import Counter, defaultdict
from collections.abc import Collection, Iterable, Mapping

from app.guardrails.model import (
    CheckResult,
    ImportEdge,
    ImportGraph,
    ImportKind,
    Rule,
    RuleSet,
    Violation,
)
from app.guardrails.rules import DEFAULT_EXCLUDE, EVERYTHING, PathMatcher, path_matcher

_Identity = tuple[str, str, str]  # rule id, source, target


class _Paths:
    """Which globs a file, or a directory target, belongs to in one graph."""

    def __init__(self, ruleset: RuleSet, graph: ImportGraph) -> None:
        self._files = graph.files
        self._exclude = path_matcher(DEFAULT_EXCLUDE + ruleset.exclude)
        self._excluded: dict[str, bool] = {}
        self._children: dict[str, tuple[str, ...]] | None = None
        used = {n for r in ruleset.rules for n in (*r.sources, *r.targets, *r.allowed)}
        self._modules = [
            (name, path_matcher(globs)) for name, globs in ruleset.modules.items() if name in used
        ]
        self._names: dict[str, frozenset[str]] = {}

    def excluded(self, path: str) -> bool:
        hit = self._excluded.get(path)
        if hit is None:
            hit = self._exclude.matches(path)
            self._excluded[path] = hit
        return hit

    def _directly_in(self, directory: str) -> tuple[str, ...]:
        if self._children is None:
            found: defaultdict[str, list[str]] = defaultdict(list)
            for file in self._files:
                if not self.excluded(file):
                    found[posixpath.dirname(file)].append(file)
            self._children = {d: tuple(files) for d, files in found.items()}
        return self._children.get(directory, ())

    def matches(self, matcher: PathMatcher, path: str) -> bool:
        if path in self._files:
            return matcher.matches(path)
        # A directory stands for the files directly in it (a Go package). It matches when
        # all of them do: if only some do, we cannot tell which one was meant.
        files = self._directly_in(path)
        return all(map(matcher.matches, files)) if files else matcher.matches(path)

    def modules(self, path: str) -> frozenset[str]:
        names = self._names.get(path)
        if names is None:
            names = frozenset(n for n, m in self._modules if self.matches(m, path))
            self._names[path] = names
        return names


def broken_side(rule: Rule, source: frozenset[str], target: frozenset[str]) -> tuple[str, str] | None:
    """The (source, target) module names that make this pair a violation, if any."""
    target_module = next((t for t in rule.targets if t in target), None)
    if target_module is None or any(t in source for t in rule.targets):
        return None
    if rule.sources == (EVERYTHING,):
        return None if any(a in source for a in rule.allowed) else (EVERYTHING, target_module)
    source_module = next((s for s in rule.sources if s in source), None)
    return (source_module, target_module) if source_module else None


def _exempt(rule: Rule, edge: ImportEdge, paths: _Paths) -> bool:
    return any(
        path_matcher((e.source,)).matches(edge.source)
        and paths.matches(path_matcher((e.target,)), edge.target)
        for e in rule.exemptions
    )


def evaluate(ruleset: RuleSet, graph: ImportGraph) -> tuple[Violation, ...]:
    """Every import that breaks a rule, in a stable order."""
    paths = _Paths(ruleset, graph)
    # Files fall into few module combinations, so each combination is decided once.
    verdicts: dict[tuple[frozenset[str], frozenset[str]], list[tuple[Rule, str, str]]] = {}
    found: list[Violation] = []
    for edge in graph.edges:
        key = (paths.modules(edge.source), paths.modules(edge.target))
        if not key[1]:
            continue
        broken = verdicts.get(key)
        if broken is None:
            sides = ((rule, broken_side(rule, *key)) for rule in ruleset.rules)
            broken = verdicts[key] = [(rule, *side) for rule, side in sides if side]
        if not broken or edge.source in graph.generated:
            continue
        if paths.excluded(edge.source) or paths.excluded(edge.target):
            continue
        for rule, source_module, target_module in broken:
            if edge.kind is ImportKind.TYPE_ONLY and not rule.include_type_only:
                continue
            if not _exempt(rule, edge, paths):
                found.append(Violation(rule.id, edge, source_module, target_module))
    return tuple(sorted(found))


def checked_files(ruleset: RuleSet, graph: ImportGraph) -> dict[str, int]:
    """How many files each module used by a rule covers after exclusions."""
    paths = _Paths(ruleset, graph)
    counts: Counter[str] = Counter()
    for path in graph.files:
        if not paths.excluded(path):
            counts.update(paths.modules(path))
    used = {n for r in ruleset.rules for n in (*r.sources, *r.targets)} - {EVERYTHING}
    return {name: counts[name] for name in sorted(used)}


# -- comparing two commits ------------------------------------------------


def _directory_moves(base: ImportGraph, renames: Mapping[str, str]) -> dict[str, str]:
    """Directories most of whose own files went to one other directory."""
    sizes = Counter(posixpath.dirname(f) for f in base.files)
    moves: defaultdict[str, Counter[str]] = defaultdict(Counter)
    for old, new in renames.items():
        if old in base.files and posixpath.dirname(old) != posixpath.dirname(new):
            moves[posixpath.dirname(old)][posixpath.dirname(new)] += 1
    result = {}
    for old, destinations in moves.items():
        new, count = min(destinations.items(), key=lambda item: (-item[1], item[0]))
        if count * 2 > sizes[old]:
            result[old] = new
    return result


class _Moves:
    def __init__(self, base: ImportGraph, head: ImportGraph, renames: Mapping[str, str]) -> None:
        self._renames = renames
        self._directories = _directory_moves(base, renames)
        self._base_files = base.files
        self._head = head.files | {posixpath.dirname(f) for f in head.files}

    def now(self, path: str) -> set[str]:
        """Where a base path lives in head. It may be in two places after a partial move."""
        table = self._renames if path in self._base_files else self._directories
        moved = table.get(path)
        if moved is None:
            return {path}
        return {moved, path} if path in self._head else {moved}


def _identity(violation: Violation) -> _Identity:
    return violation.rule_id, violation.edge.source, violation.edge.target


def _one_per_import(violations: Iterable[Violation]) -> dict[_Identity, Violation]:
    first: dict[_Identity, Violation] = {}
    for violation in violations:  # sorted, so the lowest line wins
        first.setdefault(_identity(violation), violation)
    return first


def _differing_files(base: ImportGraph, head: ImportGraph) -> set[str]:
    """Files whose imports or line positions differ. Graphs carry no content hash."""

    def signatures(graph: ImportGraph) -> dict[str, list[object]]:
        seen: defaultdict[str, list[object]] = defaultdict(list)
        for edge in graph.edges:
            seen[edge.source].append(edge)
        for path, raw in graph.unresolved:
            seen[path].append(raw)
        return seen

    before, after = signatures(base), signatures(head)
    return {f for f in head.files if f not in base.files or before.get(f) != after.get(f)}


def check(
    ruleset: RuleSet,
    base: ImportGraph,
    head: ImportGraph,
    renames: Mapping[str, str],
    *,
    changed: Collection[str] | None = None,
) -> CheckResult:
    """Compare two commits and separate new crossings from ones already there.

    A crossing is new when its file did not already import that forbidden module, and
    when it did not simply move here from another file. So splitting a file, or
    reorganising the inside of a module others already reach into, introduces nothing.

    ``changed`` names the files that differ, when the caller knows; it only affects how
    many unresolved imports are reported.
    """
    before = _one_per_import(evaluate(ruleset, base))
    after = _one_per_import(evaluate(ruleset, head))
    moves = _Moves(base, head, renames)

    known: set[_Identity] = set()
    crossing: set[tuple[str, str, str]] = set()  # rule id, source, target module
    left: Counter[tuple[str, str]] = Counter()  # rule id, target: gone from some file
    resolved = []
    for (rule_id, source, target), violation in before.items():
        places = {(rule_id, s, t) for s in moves.now(source) for t in moves.now(target)}
        known |= places
        crossing |= {(rule_id, s, violation.target_module) for s in moves.now(source)}
        if not places & after.keys():
            resolved.append(violation)
            left.update((rule_id, t) for t in moves.now(target))

    introduced, existing = [], []
    for key, violation in after.items():
        rule_id, source, target = key
        if key in known or (rule_id, source, violation.target_module) in crossing:
            existing.append(violation)
        elif left[rule_id, target] > 0:
            left[rule_id, target] -= 1
            existing.append(violation)
        else:
            introduced.append(violation)

    differing = _differing_files(base, head) if changed is None else set(changed)
    paths = _Paths(ruleset, head)
    unresolved = sum(
        1
        for path, _ in head.unresolved
        if path in differing and path not in head.generated and not paths.excluded(path)
    )
    return CheckResult(
        introduced=tuple(introduced),
        existing=tuple(existing),
        resolved=tuple(resolved),
        unresolved_in_changed_files=unresolved,
    )
