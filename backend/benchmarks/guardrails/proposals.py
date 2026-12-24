"""Compare what the engine proposes from code alone with what maintainers wrote down.

    python3 -m benchmarks.guardrails.proposals --repo PATH --spec SPEC --out DIR

For each phase that introduces documented rules, proposals are generated from the code
at the start of that phase. A documented rule counts as proposed when the proposals
forbid at least half of the (source file, target file) pairs it forbids.
"""

from __future__ import annotations

import argparse
import json
from collections import Counter
from pathlib import Path
from typing import Any

import yaml

from app.guardrails.check import broken_side, evaluate
from app.guardrails.cli import history_commits
from app.guardrails.graph import GraphBuilder
from app.guardrails.model import ImportGraph, Rule, RuleSet
from app.guardrails.rules import DEFAULT_EXCLUDE, dump_ruleset, load_ruleset, path_matcher
from app.guardrails.snapshot import GitRepository
from app.guardrails.suggest import suggest
from benchmarks.guardrails.replay import load_spec, run

COVERED_SHARE = 0.5
MOSTLY_FOLLOWED = 0.1  # at most this share of the source files break the rule at the start
HISTORY = 4

Group = tuple[frozenset[str], frozenset[str]]  # documented modules, proposed modules


def _groups(graph: ImportGraph, documented: RuleSet, proposed: RuleSet) -> Counter[Group]:
    """Files counted by which modules they belong to on each side."""
    excluded = path_matcher(DEFAULT_EXCLUDE + documented.exclude)
    sides = [
        [(name, path_matcher(globs)) for name, globs in ruleset.modules.items()]
        for ruleset in (documented, proposed)
    ]
    return Counter(
        tuple(frozenset(n for n, m in side if m.matches(path)) for side in sides)
        for path in graph.files
        if path not in graph.generated and not excluded.matches(path)
    )


def _share_forbidden(rule: Rule, proposed: RuleSet, groups: Counter[Group], *, reverse: bool) -> float:
    total = forbidden = 0
    for (doc_a, prop_a), count_a in groups.items():
        for (doc_b, prop_b), count_b in groups.items():
            if not broken_side(rule, doc_a, doc_b):
                continue
            pairs = count_a * count_b
            total += pairs
            source, target = (prop_b, prop_a) if reverse else (prop_a, prop_b)
            if any(broken_side(p, source, target) for p in proposed.rules):
                forbidden += pairs
    return forbidden / total if total else 0.0


def compare(graph: ImportGraph, documented: RuleSet, proposed: RuleSet) -> list[dict[str, Any]]:
    groups = _groups(graph, documented, proposed)
    violating = {
        rule.id: {v.edge.source for v in evaluate(RuleSet(documented.modules, (rule,), documented.exclude), graph)}
        for rule in documented.rules
    }
    rows = []
    for rule in documented.rules:
        sources = sum(
            n for (doc, _), n in groups.items()
            if rule.sources == ("*",) or doc & set(rule.sources)
        )
        broken = len(violating[rule.id])
        share = _share_forbidden(rule, proposed, groups, reverse=False)
        rows.append({
            "rule": rule.id,
            "source_files": sources,
            "violating_files": broken,
            "mostly_followed": bool(sources) and broken <= sources * MOSTLY_FOLLOWED,
            "share_proposed": round(share, 3),
            "proposed": share >= COVERED_SHARE,
            "share_of_opposite_direction_proposed": round(
                _share_forbidden(rule, proposed, groups, reverse=True), 3
            ),
        })
    return rows


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", required=True)
    parser.add_argument("--spec", required=True)
    parser.add_argument("--out", required=True)
    parser.add_argument("--replay-all", action="store_true", help="also replay with every proposal accepted unread")
    args = parser.parse_args()
    spec = load_spec(args.spec)
    repo = GitRepository(args.repo)
    builder = GraphBuilder(repo)
    seen: set[str] = set()
    rows: list[dict[str, Any]] = []
    proposals: list[dict[str, Any]] = []
    first: RuleSet | None = None
    for phase in spec["phases"]:
        documented = load_ruleset(yaml.safe_dump(phase["ruleset"], sort_keys=False))
        if {r.id for r in documented.rules} <= seen:
            continue
        graph = builder.build(phase["start"])
        found = suggest(graph, (builder.build(c) for c in history_commits(repo, phase["start"], HISTORY)))
        ruleset = RuleSet({k: v for s in found for k, v in s.modules.items()}, tuple(s.rule for s in found))
        first = first or ruleset
        rows += [
            {"phase": phase["start"], **row}
            for row in compare(graph, documented, ruleset) if row["rule"] not in seen
        ]
        proposals += [
            {"phase": phase["start"], "id": s.rule.id, "explanation": s.explanation,
             "must_not_import": {"from": [s.modules[m][0] for m in s.rule.sources],
                                 "to": [s.modules[m][0] for m in s.rule.targets]}}
            for s in found
        ]
        seen |= {r.id for r in documented.rules}
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    (out / "proposals.json").write_text(
        json.dumps({"repo": spec["name"], "documented": rows, "proposals": proposals}, indent=2) + "\n"
    )
    if args.replay_all and first and first.rules:
        accepted = {"start": spec["replay"]["since"], "ruleset": yaml.safe_load(dump_ruleset(first))}
        run(args.repo, {**spec, "phases": [accepted]}, out / "accept-all", progress=False)


if __name__ == "__main__":
    main()
