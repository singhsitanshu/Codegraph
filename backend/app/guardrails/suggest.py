"""Propose boundaries the code already keeps, from the import graph alone.

The evidence is direction. If many files in ``services`` import ``models`` and nothing in
``models`` imports ``services``, somebody is keeping that order. Two directories that
simply never mention each other prove nothing, so they are not proposed for that alone.
"""

from __future__ import annotations

import math
import posixpath
import re
from collections import Counter, defaultdict, deque
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, replace

from app.guardrails.check import evaluate
from app.guardrails.model import (
    ImportEdge,
    ImportGraph,
    ImportKind,
    Rule,
    RuleSet,
    Suggestion,
    Violation,
)
from app.guardrails.rules import DEFAULT_EXCLUDE, path_matcher

# A directory with fewer files has had too few chances to break a boundary.
MIN_MODULE_FILES = 3
# Distinct files importing the allowed way round. Below this, one-way traffic is
# plausibly chance rather than a decision.
MIN_SUPPORT = 8
# Each upper module listed in a merged rule must itself show the direction more than once.
MIN_SUPPORT_PER_TARGET = 2
# With this many violating files or fewer, and under these shares of the supporting files
# and of the lower module, imports the wrong way look like debt. Above, like no boundary.
MAX_DEBT_FILES = 5
MAX_DEBT_TO_SUPPORT = 0.1
MAX_DEBT_TO_MODULE = 0.2
# Longer lists stop being something a person can review at a glance.
MAX_TARGETS = 12
# Levels of nested siblings examined. Deeper ones are a team's internals.
MAX_LEVELS = 4
# Independent siblings rest on absence, so the bar is higher: enough siblings of real
# size that keep apart while leaning on the same shared module. The model needs one rule
# per sibling, so large families would crowd out everything else.
MIN_SIBLINGS = 4
MAX_SIBLINGS = 6
MIN_SIBLING_FILES = 5
SIBLING_WEIGHT = 0.4
# Only this many times the requested number are tested against history.
SHORTLIST_FACTOR = 4

# Directories that hold modules without being one. Their children are also compared
# across them, e.g. packages/ui with apps/web.
_CONTAINERS = frozenset(
    "src lib libs app apps packages internal pkg modules main java crates "
    "plugins features extensions addons".split()
)
# Nothing imports these by nature, so "do not import examples" says nothing.
_AUXILIARY = frozenset(
    "example examples sample samples demo demos doc docs script scripts benchmark benchmarks "
    "bench tool tools hack contrib testing testutil testutils".split()
)
# Directory names a glob cannot spell, including undecodable bytes.
_NOT_A_LITERAL_GLOB = re.compile("[*?{}\\\\\ud800-\udfff]")


@dataclass(frozen=True, slots=True)
class _Module:
    path: str
    files: int


@dataclass(frozen=True, slots=True)
class _Level:
    modules: tuple[_Module, ...]
    parents: tuple[str, ...]  # directories whose direct children these are


@dataclass(frozen=True, slots=True)
class _Candidate:
    """``lower`` modules must not import ``higher`` ones."""

    lower: tuple[str, ...]
    higher: tuple[str, ...]
    lower_files: int
    support: frozenset[str]  # files in higher importing lower
    share: float  # how much of the repository this level covers
    violating_files: int = 0
    type_only_files: int = 0  # files in lower that import higher for types only
    omitted: int = 0  # further supporting modules left out for length
    siblings: str = ""  # shared dependency, for the independent-siblings pattern

    @property
    def pairs(self) -> set[tuple[str, str]]:
        return {(low, high) for low in self.lower for high in self.higher}


# -- directory structure --------------------------------------------------


class _Tree:
    def __init__(self, files: Iterable[str]) -> None:
        self.counts: Counter[str] = Counter()
        self.children: defaultdict[str, set[str]] = defaultdict(set)
        for file in files:
            directory = posixpath.dirname(file)
            while True:
                self.counts[directory] += 1
                if not directory:
                    break
                parent = posixpath.dirname(directory)
                self.children[parent].add(directory)
                directory = parent

    def _usable(self, directory: str) -> bool:
        name = posixpath.basename(directory)
        return (
            self.counts[directory] >= MIN_MODULE_FILES
            and name.lower() not in _AUXILIARY
            and not name.startswith(".")
            and not _NOT_A_LITERAL_GLOB.search(directory)
        )

    def siblings(self, parent: str) -> list[str]:
        return sorted(c for c in self.children.get(parent, ()) if self._usable(c))

    def _unwrapped(self, parent: str) -> tuple[list[str], list[str]]:
        """Siblings with containers replaced by their contents, and the parents involved."""
        modules: list[str] = []
        parents = [parent]
        for child in self.siblings(parent):
            is_container = posixpath.basename(child) in _CONTAINERS
            inner, inner_parents = self._unwrapped(child) if is_container else ([], [])
            modules.extend(inner or [child])
            parents.extend(inner_parents if inner else [])
        return modules, parents

    def levels(self) -> list[_Level]:
        """Groups of modules worth comparing with each other, outermost first."""
        groups: dict[tuple[str, ...], list[str]] = {}
        queue = deque([("", 0)])
        while queue:
            parent, depth = queue.popleft()
            plain = self.siblings(parent)
            for group, parents in ((plain, [parent]), self._unwrapped(parent)):
                if len(group) > 1:
                    groups.setdefault(tuple(group), parents)
            # A lone child is a wrapper (src/, src/main/java/com/x) and costs no depth.
            below = depth + (len(plain) > 1)
            if below < MAX_LEVELS:
                queue.extend((child, below) for child in plain)
        return [
            _Level(tuple(_Module(p, self.counts[p]) for p in group), tuple(parents))
            for group, parents in groups.items()
        ]


# -- traffic between modules ----------------------------------------------


@dataclass(slots=True)
class _Traffic:
    """Distinct importing files for each (importer module, imported module)."""

    any_kind: dict[tuple[str, str], set[str]]
    runtime: dict[tuple[str, str], set[str]]


def _by_common_directory(
    edges: Iterable[ImportEdge], files: frozenset[str]
) -> dict[str, list[ImportEdge]]:
    """Edges by the deepest directory holding both ends: the one whose children they link.

    Lets each level look at its own edges only, which keeps large monorepos linear.
    """
    found: defaultdict[str, list[ImportEdge]] = defaultdict(list)
    for edge in edges:
        source = posixpath.dirname(edge.source).split("/")
        target = posixpath.dirname(edge.target) if edge.target in files else edge.target
        shared = []
        for a, b in zip(source, target.split("/")):
            if a != b:
                break
            shared.append(a)
        found["/".join(shared)].append(edge)
    return found


def _traffic(level: _Level, buckets: dict[str, list[ImportEdge]]) -> _Traffic:
    members = {m.path for m in level.modules}
    owner_of: dict[str, str | None] = {}

    def owner(path: str) -> str | None:
        if path not in owner_of:
            current = path
            while current and current not in members:
                current = posixpath.dirname(current)
            owner_of[path] = current or None
        return owner_of[path]

    any_kind: defaultdict[tuple[str, str], set[str]] = defaultdict(set)
    runtime: defaultdict[tuple[str, str], set[str]] = defaultdict(set)
    for edge in (e for parent in level.parents for e in buckets.get(parent, ())):
        source, target = owner(edge.source), owner(edge.target)
        if source and target and source != target:
            any_kind[source, target].add(edge.source)
            if edge.kind is ImportKind.RUNTIME:
                runtime[source, target].add(edge.source)
    return _Traffic(dict(any_kind), dict(runtime))


def _is_debt(wrong_way: int, support: int, module_files: int) -> bool:
    return (
        wrong_way <= MAX_DEBT_FILES
        and wrong_way <= support * MAX_DEBT_TO_SUPPORT
        and wrong_way <= module_files * MAX_DEBT_TO_MODULE
    )


def _directional(level: Sequence[_Module], traffic: _Traffic, share: float) -> list[_Candidate]:
    """One rule per lower module, naming every module seen to sit above it."""
    result = []
    for low in level:
        clean: list[tuple[int, str]] = []
        indebted: list[tuple[int, str]] = []
        for high in level:
            support = len(traffic.any_kind.get((high.path, low.path), ()))
            if high == low or support < MIN_SUPPORT_PER_TARGET:
                continue
            # Type-only imports are allowed by the rule, but many of them would still
            # mean the two modules know each other.
            wrong_way = len(traffic.any_kind.get((low.path, high.path), ()))
            if not wrong_way:
                clean.append((support, high.path))
            elif _is_debt(wrong_way, support, low.files):
                breaks = (low.path, high.path) in traffic.runtime
                (indebted if breaks else clean).append((support, high.path))
        # Kept apart so a team can accept the clean part without taking on the debt.
        for found in (clean, indebted):
            candidate = _merge_targets(low, found, traffic, share)
            if candidate:
                result.append(candidate)
    return _merge_sources(result)


def _merge_targets(
    low: _Module, found: list[tuple[int, str]], traffic: _Traffic, share: float
) -> _Candidate | None:
    found.sort(key=lambda item: (-item[0], item[1]))
    higher = tuple(path for _, path in found[:MAX_TARGETS])
    support = frozenset(f for h in higher for f in traffic.any_kind[h, low.path])
    if len(support) < MIN_SUPPORT:
        return None
    wrong = {f for h in higher for f in traffic.runtime.get((low.path, h), ())}
    any_wrong = {f for h in higher for f in traffic.any_kind.get((low.path, h), ())}
    # Small amounts of debt towards each module can add up to no boundary at all.
    if not _is_debt(len(any_wrong), len(support), low.files):
        return None
    return _Candidate(
        lower=(low.path,),
        higher=higher,
        lower_files=low.files,
        support=support,
        share=share,
        violating_files=len(wrong),
        type_only_files=len(any_wrong - wrong),
        omitted=len(found) - len(higher),
    )


def _merge_sources(candidates: list[_Candidate]) -> list[_Candidate]:
    """Join clean rules that forbid exactly the same modules."""
    merged: dict[object, _Candidate] = {}
    for candidate in candidates:
        key: object = frozenset(candidate.higher)
        if candidate.violating_files or candidate.type_only_files or candidate.omitted:
            key = (candidate.lower, candidate.higher)
        other = merged.get(key)
        merged[key] = candidate if other is None else replace(
            other,
            lower=other.lower + candidate.lower,
            lower_files=other.lower_files + candidate.lower_files,
            support=other.support | candidate.support,
        )
    return list(merged.values())


def _independent(level: Sequence[_Module], traffic: _Traffic, share: float) -> list[_Candidate]:
    """Siblings that all use one shared module and never each other."""
    best: tuple[int, str, list[_Module]] | None = None
    parents = {posixpath.dirname(m.path) for m in level}
    for parent in sorted(parents):
        family = [m for m in level if posixpath.dirname(m.path) == parent]
        for shared in level:
            users = [
                m for m in family
                if m != shared and m.files >= MIN_SIBLING_FILES
                and len(traffic.any_kind.get((m.path, shared.path), ())) >= MIN_SUPPORT_PER_TARGET
            ]
            rest = [m for m in family if m != shared]
            # Every sibling must take part, or we would be picking the ones that fit.
            if users != rest or not MIN_SIBLINGS <= len(users) <= MAX_SIBLINGS:
                continue
            names = [m.path for m in users]
            if any((a, b) in traffic.any_kind for a in names for b in names):
                continue
            support = sum(len(traffic.any_kind[n, shared.path]) for n in names)
            if best is None or support > best[0]:
                best = (support, shared.path, users)
    if best is None:
        return []
    _, shared_path, users = best
    return [
        _Candidate(
            lower=(m.path,),
            higher=tuple(o.path for o in users if o != m),
            lower_files=m.files,
            support=frozenset(traffic.any_kind[m.path, shared_path]),
            share=share,
            siblings=shared_path,
        )
        for m in users
    ]


# -- choosing between candidates ------------------------------------------


def _within(path: str, directory: str) -> bool:
    return path == directory or path.startswith(directory + "/")


def _implies(broad: _Candidate, narrow: _Candidate) -> bool:
    if broad is narrow or (broad.violating_files and not narrow.violating_files):
        return False
    return all(
        any(_within(low, a) and _within(high, b) for a, b in broad.pairs)
        for low, high in narrow.pairs
    )


def _without_implied(candidates: list[_Candidate]) -> list[_Candidate]:
    distinct = list({frozenset(c.pairs): c for c in reversed(candidates)}.values())[::-1]
    return [c for c in distinct if not any(_implies(other, c) for other in distinct)]


def _compiler_enforced(candidate: _Candidate, files: Sequence[str]) -> bool:
    """Go already rejects an import cycle between two single packages."""
    if len(candidate.lower) > 1 or len(candidate.higher) > 1 or candidate.siblings:
        return False
    inside = [f for f in files if any(_within(f, d) for d in candidate.lower + candidate.higher)]
    return all(f.endswith(".go") for f in inside) and len({posixpath.dirname(f) for f in inside}) == 2


def _names(paths: Iterable[str]) -> dict[str, str]:
    """The shortest path ending that tells each directory apart, usable in a rule file."""
    ordered = sorted(set(paths))
    endings: Counter[str] = Counter()
    for path in ordered:
        parts = path.split("/")
        endings.update("/".join(parts[-k:]) for k in range(1, len(parts) + 1))
    result: dict[str, str] = {}
    taken: set[str] = set()
    for path in ordered:
        parts = path.split("/")
        options = ("/".join(parts[-k:]) for k in range(1, len(parts) + 1))
        name = next((o for o in options if endings[o] == 1), path)
        name = re.sub(r"[^\w./@+-]", "-", name)
        result[path] = _unique(name, taken)
    return result


def _unique(name: str, taken: set[str]) -> str:
    candidate, n = name, 2
    while candidate in taken:
        candidate, n = f"{name}-{n}", n + 1
    taken.add(candidate)
    return candidate


def _rule_id(candidate: _Candidate, names: dict[str, str], taken: set[str]) -> str:
    lower = "-and-".join(names[p] for p in candidate.lower[:2])
    if len(candidate.lower) > 2:
        lower += "-and-others"
    if candidate.siblings:
        return _unique(f"{lower}-independent".replace("/", "-"), taken)
    higher = names[candidate.higher[0]] + ("-and-others" if len(candidate.higher) > 1 else "")
    return _unique(f"{lower}-below-{higher}".replace("/", "-"), taken)


# -- evidence -------------------------------------------------------------


def _count(n: int, noun: str) -> str:
    return f"{n} {noun}" if n == 1 else f"{n} {noun}s"


def _list(names: Sequence[str], last: str = "and", limit: int = 4) -> str:
    if len(names) > limit:
        names = [*names[: limit - 1], f"{len(names) - limit + 1} others"]
    return names[0] if len(names) == 1 else f"{', '.join(names[:-1])} {last} {names[-1]}"


def _verb(files: int, verb: str) -> str:
    return verb + "s" if files == 1 else verb


def _explain(
    candidate: _Candidate, names: dict[str, str], violations: int, held: int, tested: int
) -> str:
    lower, higher = [names[p] for p in candidate.lower], [names[p] for p in candidate.higher]
    support = len(candidate.support)
    if candidate.siblings:
        text = (
            f"{lower[0]}, {_list(higher)} all use {names[candidate.siblings]}, "
            f"but none of them imports another."
        )
    else:
        text = (
            f"{_count(support, 'file')} in {_list(higher)} {_verb(support, 'import')} "
            f"{_list(lower, 'or')}; "
        )
        back = "any of them" if len(higher) > 1 else higher[0]
        if violations:
            text += (
                f"only {_count(candidate.violating_files, 'file')} in {_list(lower, 'or')} "
                f"{_verb(candidate.violating_files, 'import')} {back} "
                f"({_count(violations, 'import')}, listed as existing debt)."
            )
        else:
            text += f"nothing in {_list(lower, 'or')} imports {back}"
            if candidate.type_only_files:
                files = _count(candidate.type_only_files, "file")
                text += f", apart from type-only imports in {files}, which are allowed"
            text += "."
        if candidate.omitted:
            text += f" Limited to the {len(higher)} modules that use it most, of {len(higher) + candidate.omitted}."
    if tested:
        if held == tested == 1:
            text += " Held in the 1 earlier snapshot checked."
        elif held == tested:
            text += f" Held in all {tested} earlier snapshots."
        else:
            text += f" Held in {held} of {tested} earlier snapshots."
    return text


def _score(candidate: _Candidate, held: int, tested: int) -> float:
    support = len(candidate.support)
    score = math.log2(1 + support)
    score *= 1 - candidate.violating_files / (support + candidate.violating_files)
    # The more files that could have broken the rule and did not, the more it means.
    score *= candidate.lower_files / (candidate.lower_files + MIN_MODULE_FILES)
    # Mild preference for boundaries that shape the whole repository.
    score *= candidate.share**0.25
    if candidate.siblings:
        score *= SIBLING_WEIGHT
    if tested:
        score *= 0.5 + held / tested  # untested sits in the middle
    return round(score, 4)


def _by_rule(violations: Iterable[Violation]) -> dict[str, list[ImportEdge]]:
    found: defaultdict[str, list[ImportEdge]] = defaultdict(list)
    for violation in violations:
        found[violation.rule_id].append(violation.edge)
    return found


def _was_testable(candidate: _Candidate, files_in: Counter[str]) -> bool:
    return any(files_in[p] for p in candidate.lower) and any(files_in[p] for p in candidate.higher)


def suggest(
    graph: ImportGraph, history: Iterable[ImportGraph] = (), *, limit: int = 10
) -> tuple[Suggestion, ...]:
    exclude = path_matcher(DEFAULT_EXCLUDE)
    files = sorted(f for f in graph.files - graph.generated if not exclude.matches(f))
    edges = [
        e for e in graph.edges
        if e.source not in graph.generated
        and not exclude.matches(e.source)
        and not exclude.matches(e.target)
    ]
    buckets = _by_common_directory(edges, graph.files)

    candidates: list[_Candidate] = []
    siblings: list[_Candidate] = []
    for level in _Tree(files).levels():
        traffic = _traffic(level, buckets)
        share = sum(m.files for m in level.modules) / len(files)
        candidates.extend(_directional(level.modules, traffic, share))
        siblings = siblings or _independent(level.modules, traffic, share)
    candidates = [
        c for c in _without_implied(candidates + siblings) if not _compiler_enforced(c, files)
    ]
    if not candidates:
        return ()
    # History moves a score by at most half, so the far tail cannot reach the result.
    candidates.sort(key=lambda c: (-_score(c, 0, 0), c.lower, c.higher))
    candidates = candidates[: limit * SHORTLIST_FACTOR]

    names = _names(
        p for c in candidates for p in (*c.lower, *c.higher, *([c.siblings] if c.siblings else []))
    )
    taken: set[str] = set()
    rules = [
        Rule(
            id=_rule_id(c, names, taken),
            sources=tuple(names[p] for p in c.lower),
            targets=tuple(names[p] for p in c.higher),
        )
        for c in candidates
    ]
    # Evaluated by the real checker, so a proposal shows exactly what enforcing it would.
    ruleset = RuleSet({name: (f"{path}/**",) for path, name in names.items()}, tuple(rules))
    today = _by_rule(evaluate(ruleset, graph))

    held: Counter[str] = Counter()
    tested: Counter[str] = Counter()
    for old in history:
        broken = _by_rule(evaluate(ruleset, old))
        present = _Tree(old.files).counts
        for rule, candidate in zip(rules, candidates, strict=True):
            if not _was_testable(candidate, present):
                continue
            tested[rule.id] += 1
            # Debt we still have is not a sign that the boundary was ignored back then.
            debt = {(e.source, e.target) for e in today.get(rule.id, ())}
            held[rule.id] += all((e.source, e.target) in debt for e in broken.get(rule.id, ()))

    suggestions = []
    for rule, candidate in zip(rules, candidates, strict=True):
        violations = tuple(today.get(rule.id, ()))
        kept, checked = held[rule.id], tested[rule.id]
        explanation = _explain(candidate, names, len(violations), kept, checked)
        suggestions.append(
            Suggestion(
                rule=replace(rule, reason=_reason(rule, candidate)),
                modules={n: ruleset.modules[n] for n in (*rule.sources, *rule.targets)},
                explanation=explanation,
                supporting_imports=len(candidate.support),
                violations=violations,
                history_checked=checked,
                score=_score(candidate, kept, checked),
            )
        )
    suggestions.sort(key=lambda s: (-s.score, s.rule.id))
    return tuple(suggestions[:limit])


def _reason(rule: Rule, candidate: _Candidate) -> str:
    """Goes into the rule file, so it states intent and no counts that would go stale."""
    lower, higher = _list(rule.sources), _list(rule.targets)
    if candidate.siblings:
        return f"{lower} stays independent of {higher}."
    return f"{higher} may use {lower}, not the other way round."
