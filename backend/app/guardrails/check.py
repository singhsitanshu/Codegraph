"""Decide which imports cross a rule, which of those a change introduced, and what to say."""

from __future__ import annotations

import posixpath
from collections import Counter, defaultdict
from collections.abc import Collection, Iterable, Mapping
from dataclasses import replace

from app.guardrails.model import (
    CheckResult,
    ImportEdge,
    ImportGraph,
    ImportKind,
    Mode,
    Note,
    NotedImport,
    Rule,
    RuleSet,
    Violation,
)
from app.guardrails.rules import DEFAULT_EXCLUDE, EVERYTHING, TEST_GLOBS, PathMatcher, path_matcher

_Identity = tuple[str, str, str]  # rule id, source, target
_IMPLICIT_PACKAGES = (".java", ".go")  # neighbours are visible without an import
_Boundary = tuple[str, str, str]  # rule id, source module, target module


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
                found[posixpath.dirname(file)].append(file)
            self._children = {d: tuple(files) for d, files in found.items()}
        return self._children.get(directory, ())

    def matches(self, matcher: PathMatcher, path: str) -> bool:
        if path in self._files:
            return matcher.matches(path)
        # A directory stands for the files directly in it (a Go package). It matches when
        # all of them do: if only some do, we cannot tell which one was meant.
        files = [f for f in self._directly_in(path) if not self.excluded(f)]
        return all(map(matcher.matches, files)) if files else matcher.matches(path)

    def modules(self, path: str) -> frozenset[str]:
        names = self._names.get(path)
        if names is None:
            names = frozenset(n for n, m in self._modules if self.matches(m, path))
            self._names[path] = names
        return names

    def possible_modules(self, path: str) -> frozenset[str]:
        """Like ``modules``, but a directory counts if any file in it does, tests included."""
        if path in self._files:
            return self.modules(path)
        candidates = (path, *self._directly_in(path))
        return frozenset(n for n, m in self._modules if any(map(m.matches, candidates)))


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
        self._origins = {new: old for old, new in renames.items()}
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

    def origin(self, path: str) -> str:
        return self._origins.get(path, path)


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
    base_ruleset: RuleSet | None = None,
) -> CheckResult:
    """Compare two commits and separate new crossings from ones already there.

    A crossing is new when its file did not already import that forbidden module, and
    when it did not simply move here from another file. So splitting a file, or
    reorganising the inside of a module others already reach into, introduces nothing.

    ``changed`` names the files that differ, when the caller knows; it only affects how
    many unresolved imports are reported.

    ``base_ruleset`` is what applied before, if the change edits the rules too. An import
    that already crossed the same rule then is not new, even if the globs moved with it.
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

    if base_ruleset is not None:
        # Only the very same import counts here. Its wider module would not do: narrowing a
        # rule must not turn old imports of the rest into cover for a new one.
        for rule_id, source, target in _one_per_import(evaluate(base_ruleset, base)):
            known |= {(rule_id, s, t) for s in moves.now(source) for t in moves.now(target)}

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
        notes=_notes(ruleset, base, head, moves, introduced, base_ruleset),
    )


# -- what to say about it -------------------------------------------------


def _notes(
    ruleset: RuleSet,
    base: ImportGraph,
    head: ImportGraph,
    moves: _Moves,
    introduced: list[Violation],
    base_ruleset: RuleSet | None,
) -> tuple[Note, ...]:
    if not introduced:
        return ()
    grouped: defaultdict[_Boundary, list[Violation]] = defaultdict(list)
    for v in introduced:
        grouped[v.rule_id, v.source_module, v.target_module].append(v)

    evidence = _Evidence(ruleset, base, head, moves, base_ruleset)
    rules = {rule.id: rule for rule in ruleset.rules}
    notes = []
    for (rule_id, source_module, target_module), violations in sorted(grouped.items()):
        rule, imports = rules[rule_id], evidence.imports(violations)
        in_code, in_tests = evidence.linked(source_module, target_module)
        first = not in_code
        if rule.mode is Mode.ADVISE:
            # Silence is the default. Later crossings and code that merely moved taught
            # reviewers to ignore the notes; see benchmarks/guardrails/ADVISORY_PLAN.md.
            imports = tuple(i for i in imports if not i.moved)
            if not first or not imports:
                continue
        opposite, loop = evidence.opposite(source_module, target_module)
        notes.append(
            Note(
                rule, source_module, target_module, imports, first,
                opposite_files=opposite, tests_did=first and in_tests, loop=loop,
            )
        )
    notes.sort(key=lambda n: n.rule.mode is not Mode.BLOCK)  # stable: blocking ones first
    return tuple(notes)


class _Evidence:
    """What the two graphs say about new crossings."""

    def __init__(
        self,
        ruleset: RuleSet,
        base: ImportGraph,
        head: ImportGraph,
        moves: _Moves,
        base_ruleset: RuleSet | None,
    ) -> None:
        self._base, self._head, self._moves = base, head, moves
        self._before, self._after = _Paths(ruleset, base), _Paths(ruleset, head)
        # When the change edits the globs too, the modules of base are the ones they named then.
        self._named_before = base_ruleset and _Paths(
            replace(ruleset, modules=base_ruleset.modules), base
        )
        self._origins: dict[tuple[str, str], ImportEdge] = {}
        for edge in base.edges:
            for source in moves.now(edge.source):
                for target in moves.now(edge.target):
                    known = self._origins.get((source, target))
                    if known is None or known.kind is ImportKind.TYPE_ONLY:
                        self._origins[source, target] = edge

    def _modules(self, path: str) -> frozenset[str]:
        """Modules of a base path under any reading, so that "first" is never an overstatement."""
        names = self._before.possible_modules(path)
        if self._named_before:
            names |= self._named_before.possible_modules(path)
            names = names.union(*(self._after.possible_modules(p) for p in self._moves.now(path)))
        return names

    def linked(self, source_module: str, target_module: str) -> tuple[bool, bool]:
        """Whether code, and whether tests, had any import this way in base.

        Every other exempt kind counts as code, so that "first" is never an overstatement.
        """
        is_test = path_matcher(TEST_GLOBS).matches
        in_tests = False
        for edge in self._base.edges:
            if target_module not in self._modules(edge.target):
                continue
            source = self._modules(edge.source)
            if target_module not in source and source_module in (EVERYTHING, *source):
                if not (is_test(edge.source) or is_test(edge.target)):
                    return True, in_tests
                in_tests = True
        return False, in_tests

    def opposite(self, source_module: str, target_module: str) -> tuple[int, bool]:
        """Files importing the usual way round in base, and whether any still do."""

        def files(paths: _Paths, graph: ImportGraph) -> set[str]:
            return {
                e.source
                for e in graph.edges
                if source_module in paths.modules(e.target) - paths.modules(e.source)
                and target_module in paths.modules(e.source) - paths.modules(e.target)
                and not paths.excluded(e.source)
            }

        if source_module == EVERYTHING:
            return 0, False
        before = files(self._named_before or self._before, self._base)
        return len(before), bool(files(self._after, self._head))

    def imports(self, violations: list[Violation]) -> tuple[NotedImport, ...]:
        """The statements behind the crossings, in order."""
        links = {(e.source, e.target) for e in self._head.edges}
        grouped: defaultdict[tuple[str, int, str], list[Violation]] = defaultdict(list)
        for v in violations:
            grouped[v.edge.source, v.edge.line, v.edge.statement].append(v)
        result = []
        for same in grouped.values():
            moved = [self._moved(v.edge) for v in same]
            # If any file it reaches is newly imported, the statement is new after all.
            causes = {m for ms in moved for m in ms} if all(moved) else set()
            targets = tuple(v.edge.target for v in same)
            returned = any((target, same[0].edge.source) in links for target in targets)
            result.append(NotedImport(same[0].edge, targets, tuple(sorted(causes)), returned))
        return tuple(result)

    def _moved(self, edge: ImportEdge) -> list[tuple[str, str]]:
        """The moves that made existing use cross, if that is what happened."""
        origin = self._origins.get((edge.source, edge.target))
        if origin is None:
            return self._parted(edge)
        if (origin.kind, edge.kind) == (ImportKind.TYPE_ONLY, ImportKind.RUNTIME):
            return []  # needing at run time what was only a type is a new dependency
        ends = (origin.source, edge.source), (origin.target, edge.target)
        moved = [(old, new) for old, new in ends if old != new]
        # When both ends moved, name the one that changed module.
        crossed = [
            (old, new) for old, new in moved if self._before.modules(old) != self._after.modules(new)
        ]
        return crossed or moved

    def _parted(self, edge: ImportEdge) -> list[tuple[str, str]]:
        """Files of one Java or Go package use each other without an import, until one moves."""
        if not edge.source.endswith(_IMPLICIT_PACKAGES):
            return []
        source, target = self._moves.origin(edge.source), self._moves.origin(edge.target)
        if posixpath.dirname(source) != posixpath.dirname(target):
            return []
        ends = (source, edge.source), (target, edge.target)
        return [(old, new) for old, new in ends if old != new]
