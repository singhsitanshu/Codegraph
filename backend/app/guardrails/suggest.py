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
# With this many violating files or fewer, a person can still work through the debt.
MAX_DEBT_FILES = 5
# And under these shares of the supporting files and of the lower module, imports the
# wrong way look like debt. Above, like no boundary.
MAX_DEBT_TO_SUPPORT = 0.1
MAX_DEBT_TO_MODULE = 0.2
# Longer lists stop being something a person can review at a glance.
MAX_TARGETS = 8
# Levels of nested siblings examined. Deeper ones are a team's internals.
MAX_LEVELS = 4
# Proposals scoring below this share of the best one are left out. A repository's layers
# score close together; what trails far behind is helpers, which bury them in the list.
MIN_SCORE_TO_BEST = 0.1
# Only this many times the requested number are tested against history.
SHORTLIST_FACTOR = 4

# Nothing imports these by nature, so "do not import examples" says nothing.
_AUXILIARY = frozenset(
    "example examples sample samples demo demos doc docs script scripts benchmark benchmarks "
    "bench tool tools hack contrib testing testutil testutils".split()
)
# Directory names a glob cannot spell, including undecodable bytes.
_NOT_A_LITERAL_GLOB = re.compile("[*?{}\\\\\ud800-\udfff]")


@dataclass(frozen=True, slots=True)
class _Candidate:
    """``lower`` must not import any of ``higher``. All are children of one directory."""

    lower: str
    higher: tuple[str, ...]
    support: frozenset[str]  # files in higher importing lower
    coverage: float  # share of the repository's file pairs the rule speaks about
    violating_files: int = 0
    type_only_files: int = 0  # files in lower that import higher for types only
    omitted: int = 0  # further modules left out for length
    implied: tuple[tuple[str, str], ...] = ()  # (higher module, module it sits above)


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

    def levels(self) -> list[tuple[str, list[str]]]:
        """Directories with several modules inside, outermost first.

        Only siblings are compared. Setting models/ against one package of modules/ would
        forbid part of what the two parents may well be allowed to do.
        """
        result = []
        queue = deque([("", 0)])
        while queue:
            parent, depth = queue.popleft()
            siblings = sorted(c for c in self.children.get(parent, ()) if self._usable(c))
            if len(siblings) > 1:
                result.append((parent, siblings))
                depth += 1
            # A lone child is a wrapper (src/, src/main/java/com/x) and costs no depth.
            if depth < MAX_LEVELS:
                queue.extend((child, depth) for child in siblings)
        return result


# -- traffic between modules ----------------------------------------------


@dataclass(slots=True)
class _Traffic:
    """Distinct importing files for each (importer module, imported module)."""

    any_kind: defaultdict[tuple[str, str], set[str]]
    runtime: defaultdict[tuple[str, str], set[str]]


def _traffic(edges: Iterable[ImportEdge], files: frozenset[str]) -> dict[str, _Traffic]:
    """Traffic between the children of each directory.

    An import links two siblings in exactly one place, below the deepest directory that
    holds both ends, so one pass serves every level.
    """
    found: defaultdict[str, _Traffic] = defaultdict(
        lambda: _Traffic(defaultdict(set), defaultdict(set))
    )
    for edge in edges:
        source = posixpath.dirname(edge.source).split("/")
        target = (posixpath.dirname(edge.target) if edge.target in files else edge.target).split("/")
        depth = next((i for i, (a, b) in enumerate(zip(source, target)) if a != b), None)
        if depth is None:
            continue  # one end sits directly in a directory above the other
        pair = "/".join(source[: depth + 1]), "/".join(target[: depth + 1])
        traffic = found["/".join(source[:depth])]
        traffic.any_kind[pair].add(edge.source)
        if edge.kind is ImportKind.RUNTIME:
            traffic.runtime[pair].add(edge.source)
    return found


def _small_share(wrong_way: int, support: int, module_files: int) -> bool:
    return (
        wrong_way <= support * MAX_DEBT_TO_SUPPORT
        and wrong_way <= module_files * MAX_DEBT_TO_MODULE
    )


class _Order:
    """Which modules of one level sit above which, and on what evidence."""

    def __init__(self, modules: list[str], traffic: _Traffic, counts: Counter[str]) -> None:
        self.modules = modules
        self.counts = counts
        self.users = traffic.any_kind
        self.runtime = traffic.runtime
        self.direct = {
            (low, high): len(self.users[high, low])
            for low in modules
            for high in modules
            if low != high and self._is_above(high, low)
        }
        self._above = {
            low: [h for h in modules if self.direct.get((low, h), 0) >= MIN_SUPPORT]
            for low in modules
        }

    def _is_above(self, high: str, low: str) -> bool:
        support = len(self.users[high, low])
        # Type-only imports are allowed by the rule and add no debt, but many of them
        # would still mean the two modules know each other.
        return (
            support >= MIN_SUPPORT_PER_TARGET
            and len(self.runtime[low, high]) <= MAX_DEBT_FILES
            and _small_share(len(self.users[low, high]), support, self.counts[low])
        )

    def implied(self, low: str) -> dict[str, str]:
        """Modules above ``low`` only by way of others, each with the one it sits above."""
        via: dict[str, str] = {}
        queue = deque(self._above[low])
        seen = {low, *queue}
        while queue:
            middle = queue.popleft()
            for high in self._above[middle]:
                if high in seen:
                    continue
                seen.add(high)
                # Nothing but the order speaks for these, so one import disproves it.
                if not self.users[low, high]:
                    queue.append(high)
                    if (low, high) not in self.direct:
                        via[high] = middle
        return via

    def candidate(self, low: str, total_files: int) -> _Candidate | None:
        """One rule per lower module, naming the modules that sit above it."""
        direct = sorted((-n, high) for (lower, high), n in self.direct.items() if lower == low)
        implied = self.implied(low)
        higher: list[str] = []
        support: set[str] = set()
        wrong: set[str] = set()
        for _, high in direct:
            # Small debts towards several modules can add up to no boundary at all.
            more_support = support | self.users[high, low]
            more_wrong = wrong | self.users[low, high]
            if _small_share(len(more_wrong), len(more_support), self.counts[low]):
                higher.append(high)
                support, wrong = more_support, more_wrong
        if len(support) < MIN_SUPPORT:
            return None
        higher += sorted(implied, key=lambda m: (-self.counts[m], m))
        shown = higher[:MAX_TARGETS]
        support = {f for high in shown for f in self.users[high, low]}
        wrong = {f for high in shown for f in self.users[low, high]}
        runtime = {f for high in shown for f in self.runtime[low, high]}
        return _Candidate(
            lower=low,
            higher=tuple(shown),
            support=frozenset(support),
            coverage=self.counts[low] * sum(self.counts[h] for h in shown) / total_files**2,
            violating_files=len(runtime),
            type_only_files=len(wrong - runtime),
            omitted=len(higher) - len(shown),
            implied=tuple((h, implied[h]) for h in shown if h in implied),
        )


def _within(path: str, directory: str) -> bool:
    return path == directory or path.startswith(directory + "/")


def _compiler_enforced(candidate: _Candidate, files: Sequence[str]) -> bool:
    """Go already rejects an import cycle between two single packages."""
    if len(candidate.higher) > 1:
        return False
    inside = [f for f in files if any(_within(f, d) for d in (candidate.lower, *candidate.higher))]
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
    higher = names[candidate.higher[0]] + ("-and-others" if len(candidate.higher) > 1 else "")
    return _unique(f"{names[candidate.lower]}-below-{higher}".replace("/", "-"), taken)


# -- evidence -------------------------------------------------------------


def _count(n: int, noun: str) -> str:
    return f"{n} {noun}" if n == 1 else f"{n} {noun}s"


def _list(names: Sequence[str], limit: int = 4) -> str:
    if len(names) > limit:
        names = [*names[: limit - 1], f"{len(names) - limit + 1} others"]
    return names[0] if len(names) == 1 else f"{', '.join(names[:-1])} and {names[-1]}"


def _verb(files: int, verb: str) -> str:
    return verb + "s" if files == 1 else verb


def _explain(
    candidate: _Candidate, names: dict[str, str], violations: int, held: int, tested: int
) -> str:
    lower = names[candidate.lower]
    implied = dict(candidate.implied)
    direct = [names[p] for p in candidate.higher if p not in implied]
    support, wrong = len(candidate.support), candidate.violating_files
    back = "any of them" if len(direct) > 1 else direct[0]
    text = f"{_count(support, 'file')} in {_list(direct)} {_verb(support, 'import')} {lower}; "
    if violations:
        text += (
            f"only {_count(wrong, 'file')} in {lower} {_verb(wrong, 'import')} {back} "
            f"({_count(violations, 'import')}, listed as existing debt)."
        )
    else:
        text += f"nothing in {lower} imports {back}"
        if candidate.type_only_files:
            files = _count(candidate.type_only_files, "file")
            text += f", apart from type-only imports in {files}, which are allowed"
        text += "."
    if implied:
        high, middle = candidate.implied[0]
        text += (
            f" {_list([names[p] for p in implied])} hardly {'use' if len(implied) > 1 else 'uses'} "
            f"{lower} directly and {'are' if len(implied) > 1 else 'is'} included because of the "
            f"order: {names[high]} sits above {names[middle]}, which sits above {lower}, and "
            f"nothing in {lower} imports {names[high]}."
        )
    if candidate.omitted:
        shown = len(candidate.higher)
        text += f" Limited to {shown} of the {shown + candidate.omitted} modules above it."
    if tested:
        how = "Held at least this well" if violations else "Held"
        if held < tested:
            text += f" {how} in {held} of {tested} earlier snapshots."
        elif tested == 1:
            text += f" {how} in the 1 earlier snapshot checked."
        else:
            text += f" {how} in all {tested} earlier snapshots."
    return text


def _score(candidate: _Candidate, held: int, tested: int) -> float:
    support = len(candidate.support)
    score = math.log2(1 + support)
    score *= 1 - candidate.violating_files / (support + candidate.violating_files)
    # The two sides' shares of the repository, averaged geometrically. This puts its main
    # layers ahead of small helpers that everything happens to use.
    score *= math.sqrt(candidate.coverage)
    if tested:
        score *= 0.5 + held / tested  # untested sits in the middle
    return round(score, 4)


def _by_rule(violations: Iterable[Violation]) -> dict[str, list[ImportEdge]]:
    found: defaultdict[str, list[ImportEdge]] = defaultdict(list)
    for violation in violations:
        found[violation.rule_id].append(violation.edge)
    return found


def _files(edges: Iterable[ImportEdge]) -> int:
    return len({e.source for e in edges})


def _was_testable(candidate: _Candidate, files_in: Counter[str]) -> bool:
    return files_in[candidate.lower] > 0 and any(files_in[p] for p in candidate.higher)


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
    tree = _Tree(files)
    traffic = _traffic(edges, graph.files)
    candidates: list[_Candidate] = []
    for parent, modules in tree.levels():
        if parent in traffic:
            order = _Order(modules, traffic[parent], tree.counts)
            found = (order.candidate(low, len(files)) for low in modules)
            candidates.extend(c for c in found if c and not _compiler_enforced(c, files))
    if not candidates:
        return ()
    # History moves a score by at most half, so the far tail cannot reach the result.
    candidates.sort(key=lambda c: (-_score(c, 0, 0), c.lower, c.higher))
    candidates = candidates[: limit * SHORTLIST_FACTOR]

    names = _names(p for c in candidates for p in (c.lower, *c.higher))
    taken: set[str] = set()
    rules = [
        Rule(
            id=_rule_id(c, names, taken),
            sources=(names[c.lower],),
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
            # Not the same imports, but no more of them: steady debt is a boundary being
            # kept about as well as today, not one that was ignored back then.
            held[rule.id] += _files(broken.get(rule.id, ())) <= _files(today.get(rule.id, ()))

    suggestions = []
    for rule, candidate in zip(rules, candidates, strict=True):
        violations = tuple(today.get(rule.id, ()))
        kept, checked = held[rule.id], tested[rule.id]
        explanation = _explain(candidate, names, len(violations), kept, checked)
        suggestions.append(
            Suggestion(
                rule=replace(rule, reason=_reason(rule)),
                modules={n: ruleset.modules[n] for n in (*rule.sources, *rule.targets)},
                explanation=explanation,
                supporting_imports=len(candidate.support),
                violations=violations,
                history_checked=checked,
                score=_score(candidate, kept, checked),
            )
        )
    suggestions.sort(key=lambda s: (-s.score, s.rule.id))
    worthwhile = suggestions[0].score * MIN_SCORE_TO_BEST
    return tuple(s for s in suggestions[:limit] if s.score >= worthwhile)


def _reason(rule: Rule) -> str:
    """Goes into the rule file, so it states intent and no counts that would go stale."""
    return f"{_list(rule.targets)} may use {rule.sources[0]}, not the other way round."
