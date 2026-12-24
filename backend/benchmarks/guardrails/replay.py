"""Replay a repository's first-parent history through the guardrails check.

    python3 -m benchmarks.guardrails.replay --repo PATH --spec benchmarks/guardrails/repos/NAME.yml --out DIR

Each source-touching change is checked exactly as a pull request would be: the parent
and the commit are built into import graphs and handed to ``check.check``. Output is
deterministic apart from the elapsed time.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from app.guardrails.graph import GraphBuilder
from app.guardrails.model import CheckResult, ImportGraph, LanguageAdapter, RuleSet, Violation
from app.guardrails.rules import DEFAULT_EXCLUDE, path_matcher
from app.guardrails.snapshot import GitError, GitRepository

_WINDOW = 200  # commits whose blobs are prefetched together in a partial clone


@dataclass(slots=True)
class _Phase:
    start_index: int  # first chain index where the ruleset applies; 0 if before the range
    ruleset: RuleSet


@dataclass(slots=True)
class _Run:
    events: list[dict[str, Any]] = field(default_factory=list)
    # Violating edges still present, by (source, target); the dicts live inside events.
    live: dict[tuple[str, str], list[dict[str, Any]]] = field(default_factory=dict)


def load_spec(path: str | Path) -> dict[str, Any]:
    spec = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
    if not isinstance(spec, dict) or "replay" not in spec or not spec.get("phases"):
        raise ValueError(f"{path}: spec needs 'replay' and at least one phase")
    return spec


def event_id(repo_name: str, commit: str, rule_id: str) -> str:
    return hashlib.sha256(f"{repo_name}\0{commit}\0{rule_id}".encode()).hexdigest()[:12]


def sample_events(events: Sequence[dict[str, Any]], count: int) -> list[dict[str, Any]]:
    ordered = sorted(events, key=lambda e: hashlib.sha256(e["id"].encode()).hexdigest())
    return ordered[:count]


def _phase_index(repo: GitRepository, start: str, since: str, chain: list[str]) -> int:
    """Chain index of the first commit that contains ``start``."""
    sha = repo.resolve(start)
    if sha == since or repo.is_ancestor(sha, since):
        return 0
    if sha in chain:
        return chain.index(sha)
    for i, commit in enumerate(chain):
        if repo.is_ancestor(sha, commit):
            return i
    raise GitError(f"phase start {start} is not in the replay range")


def _log(message: str) -> None:
    print(message, file=sys.stderr, flush=True)


def run(
    repo_path: str | Path,
    spec: dict[str, Any],
    out_dir: str | Path,
    *,
    sample: int | None = None,
    max_commits: int | None = None,
    adapters: Sequence[LanguageAdapter] | None = None,
    cache_dir: str | Path | None = None,
    check_fn: Callable[..., CheckResult] | None = None,
    evaluate_fn: Callable[[RuleSet, ImportGraph], Sequence[Violation]] | None = None,
    load_ruleset_fn: Callable[[str], RuleSet] | None = None,
    progress: bool = True,
) -> dict[str, Any]:
    if check_fn is None or evaluate_fn is None:
        from app.guardrails.check import check, evaluate

        check_fn, evaluate_fn = check_fn or check, evaluate_fn or evaluate
    if load_ruleset_fn is None:
        from app.guardrails.rules import load_ruleset

        load_ruleset_fn = load_ruleset

    started = time.monotonic()
    name = str(spec.get("name", Path(repo_path).name))
    url = str(spec["url"]).rstrip("/") if spec.get("url") else None
    repo = GitRepository(repo_path)
    builder = GraphBuilder(repo, adapters, cache_dir=cache_dir)
    try:
        since = repo.resolve(str(spec["replay"]["since"]))
        until = repo.resolve(str(spec["replay"]["until"]))
        all_pairs = repo.first_parent(since, until)
        full_chain = [commit for commit, _ in all_pairs]
        total_changes = len(all_pairs)
        pairs = all_pairs if max_commits is None else all_pairs[:max_commits]
        chain = [commit for commit, _ in pairs]

        phases = sorted(
            (
                _Phase(
                    _phase_index(repo, str(p["start"]), since, full_chain),
                    load_ruleset_fn(yaml.safe_dump(p["ruleset"], sort_keys=False)),
                )
                for p in spec["phases"]
            ),
            key=lambda p: p.start_index,
        )

        def phase_at(index: int) -> _Phase | None:
            current = None
            for phase in phases:
                if phase.start_index <= index:
                    current = phase
            return current

        start_ruleset = phases[0].ruleset
        start_graph = builder.build(since)
        debt = len(evaluate_fn(start_ruleset, start_graph))
        _log(f"{name}: {len(chain)} of {total_changes} changes, {debt} violations at start")

        state = _Run()
        source_touching = 0
        last_graph = start_graph
        window_start, changes = 0, []
        if repo.partial:
            repo.prefetch(
                entry.sha for path, entry in repo.tree_entries(since).items() if _relevant(builder, path)
            )

        for i, (commit, parent) in enumerate(pairs):
            if i >= window_start + len(changes):
                window_start = i
                changes = [repo.changed(p, c) for c, p in pairs[i : i + _WINDOW]]
                if repo.partial:
                    repo.prefetch(
                        sha for diff in changes for path, sha in diff.items() if sha and _relevant(builder, path)
                    )
            diff = changes[i - window_start]
            touches_source = any(builder.is_source(p) for p in diff)
            if touches_source or any(builder.is_config(p) for p in diff):
                base = builder.build(parent)
                head = builder.build(commit)
                renames = repo.renames(parent, commit)
                _advance_tracked(state, head, renames, commit)
                last_graph = head
                phase = phase_at(i)
                if touches_source and phase is not None:
                    source_touching += 1
                    previous = phase_at(i - 1)
                    result = check_fn(
                        phase.ruleset,
                        base,
                        head,
                        renames,
                        base_ruleset=previous.ruleset if previous and previous is not phase else None,
                    )
                    _record(state, repo, name, url, commit, phase.ruleset, result)
            if progress and (i + 1) % 50 == 0:
                _log(f"  {i + 1}/{len(chain)} commits, {len(state.events)} events")

        if chain:
            last_graph = builder.build(chain[-1])
        # Tests and vendored code are never checked, so they do not count as coverage.
        excluded = path_matcher(DEFAULT_EXCLUDE).matches
        internal = sum(not excluded(e.source) for e in last_graph.edges)
        unresolved = sum(not excluded(path) for path, _ in last_graph.unresolved)
        events = state.events
        summary = {
            "name": name,
            "split": spec.get("split"),
            "language": spec.get("language"),
            "since": since,
            "until": until,
            "replayed_until": chain[-1] if chain else since,
            "changes_in_range": total_changes,
            "changes_replayed": len(chain),
            "source_touching_changes": source_touching,
            "events": len(events),
            "violations": sum(len(e["violations"]) for e in events),
            "violations_existing_at_start": debt,
            "internal_imports": internal,
            "unresolved_imports": unresolved,
            "unresolved_share": round(unresolved / (unresolved + internal), 6) if unresolved + internal else 0.0,
            "files_reused_incrementally": builder.reused_files,
            "elapsed_seconds": round(time.monotonic() - started, 2),
        }
    finally:
        builder.close()
        repo.close()

    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    _write_jsonl(out / "events.jsonl", events)
    if sample is not None:
        _write_jsonl(out / "sample.jsonl", sample_events(events, sample))
    (out / "summary.json").write_text(json.dumps(summary, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    _log(f"{name}: {len(events)} events in {summary['elapsed_seconds']}s")
    return summary


def _relevant(builder: GraphBuilder, path: str) -> bool:
    return builder.is_source(path) or builder.is_config(path)


def _write_jsonl(path: Path, rows: Sequence[dict[str, Any]]) -> None:
    with path.open("w", encoding="utf-8") as handle:
        for row in rows:
            handle.write(json.dumps(row, sort_keys=True) + "\n")


def _advance_tracked(state: _Run, head: ImportGraph, renames: dict[str, str], commit: str) -> None:
    """Follow tracked edges through this commit: carry them over renames, mark vanished ones."""
    if not state.live:
        return
    present = {(e.source, e.target) for e in head.edges}
    carried: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for (source, target), items in state.live.items():
        key = (renames.get(source, source), renames.get(target, target))
        if key in present:
            carried.setdefault(key, []).extend(items)
        else:
            for record in items:
                record["survived_until"] = False
                record["disappeared_at"] = commit
    state.live = carried


def _record(
    state: _Run,
    repo: GitRepository,
    name: str,
    url: str | None,
    commit: str,
    ruleset: RuleSet,
    result: CheckResult,
) -> None:
    by_rule: dict[str, list[Violation]] = {}
    for violation in result.introduced:
        by_rule.setdefault(violation.rule_id, []).append(violation)
    if not by_rule:
        return
    reasons = {rule.id: rule.reason for rule in ruleset.rules}
    date, subject = repo.commit_info(commit)
    for rule_id in sorted(by_rule):
        records = []
        for v in sorted(by_rule[rule_id], key=lambda v: (v.edge.source, v.edge.line, v.edge.target, v.edge.statement)):
            record = {
                "source": v.edge.source,
                "line": v.edge.line,
                "statement": v.edge.statement,
                "target": v.edge.target,
                "source_module": v.source_module,
                "target_module": v.target_module,
                "survived_until": True,
                "disappeared_at": None,
            }
            records.append(record)
            state.live.setdefault((v.edge.source, v.edge.target), []).append(record)
        state.events.append(
            {
                "id": event_id(name, commit, rule_id),
                "repo": name,
                "commit": commit,
                "url": f"{url}/commit/{commit}" if url else None,
                "date": date,
                "subject": subject,
                "rule_id": rule_id,
                "reason": reasons.get(rule_id, ""),
                "violations": records,
            }
        )


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--repo", required=True, help="path to a local clone")
    parser.add_argument("--spec", required=True, help="repository spec YAML")
    parser.add_argument("--out", required=True, help="output directory")
    parser.add_argument("--sample", type=int, help="also write sample.jsonl with this many events, by hash order")
    parser.add_argument("--max-commits", type=int, help="replay only the first N changes (smoke runs)")
    parser.add_argument("--cache-dir", help="on-disk cache for parsed file facts")
    args = parser.parse_args(argv)
    try:
        run(
            args.repo,
            load_spec(args.spec),
            args.out,
            sample=args.sample,
            max_commits=args.max_commits,
            cache_dir=args.cache_dir,
        )
    except Exception as exc:  # a spec, rule or git problem: report it plainly, not a traceback
        _log(f"error: {type(exc).__name__}: {exc}")
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
