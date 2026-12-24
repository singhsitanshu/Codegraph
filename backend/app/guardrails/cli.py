"""``python -m app.guardrails suggest|check``.

Exit codes: 0 pass, 1 new violations, 2 could not check. A check that could not run, or
that had nothing to run, is never reported as a pass.
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Iterator, Sequence
from datetime import datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING

from app.guardrails import report
from app.guardrails.check import check, checked_files
from app.guardrails.model import ImportGraph, RuleSet, Suggestion
from app.guardrails.rules import (
    EVERYTHING,
    FORMAT_VERSION,
    RuleError,
    dump_modules,
    dump_rule,
    load_ruleset,
)
from app.guardrails.suggest import suggest

if TYPE_CHECKING:
    from app.guardrails.graph import GraphBuilder
    from app.guardrails.snapshot import GitRepository

DEFAULT_RULES = ".codegraph/architecture.yml"
DEFAULT_HISTORY = 4
HISTORY_WINDOW = timedelta(days=365)

PASS, VIOLATIONS, CANNOT_CHECK = 0, 1, 2


class CannotCheck(Exception):
    """A condition the user has to fix before a verdict is possible."""


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m app.guardrails")
    commands = parser.add_subparsers(dest="command", required=True)

    propose = commands.add_parser("suggest", help="propose boundaries the code already keeps")
    propose.add_argument("--repo", default=".")
    propose.add_argument("--ref", default="HEAD")
    propose.add_argument(
        "--history", type=_non_negative, default=DEFAULT_HISTORY, metavar="N",
        help="earlier commits to test proposals against (default: %(default)s)",
    )
    propose.add_argument("--write", type=Path, metavar="PATH", help="write a rule file to review")
    propose.add_argument("--format", choices=("text", "json"), default="text")

    verify = commands.add_parser(
        "check",
        help="find imports that newly cross a boundary",
        description="Compares commits. Uncommitted changes are not looked at.",
    )
    verify.add_argument("--repo", default=".")
    verify.add_argument("--base", required=True, metavar="REF")
    verify.add_argument("--head", default="HEAD", metavar="REF")
    source = verify.add_mutually_exclusive_group()
    source.add_argument(
        "--rules", default=DEFAULT_RULES, metavar="PATH",
        help="rule file inside the repository, read from head (default: %(default)s)",
    )
    source.add_argument("--rules-file", type=Path, metavar="PATH", help="rule file on disk")
    verify.add_argument("--format", choices=("text", "markdown", "json"), default="text")
    return parser


def _non_negative(text: str) -> int:
    value = int(text)
    if value < 0:
        raise ValueError(text)
    return value


# -- suggest --------------------------------------------------------------


def _history_commits(repo: GitRepository, ref: str, wanted: int) -> list[str]:
    """Evenly spaced first-parent ancestors from the year before ``ref``, newest first."""
    from app.guardrails.snapshot import GitError

    head = repo.resolve(ref)
    if not wanted:
        return []
    oldest = datetime.fromisoformat(repo.commit_info(head)[0]) - HISTORY_WINDOW

    def ancestor(distance: int) -> str | None:
        try:
            commit = repo.resolve(f"{head}~{distance}")
        except GitError:
            return None  # before the first commit, or cut off by a shallow clone
        return commit if datetime.fromisoformat(repo.commit_info(commit)[0]) >= oldest else None

    # Find how far back the year reaches: double until past it, then bisect.
    inside, outside = 0, 1
    while ancestor(outside):
        inside, outside = outside, outside * 2
    while outside - inside > 1:
        middle = (inside + outside) // 2
        inside, outside = (middle, outside) if ancestor(middle) else (inside, middle)

    distances = sorted({round(inside * i / wanted) for i in range(1, wanted + 1)} - {0})
    return [commit for d in distances if (commit := ancestor(d))]


def _proposal_file(suggestions: Sequence[Suggestion]) -> str:
    """A valid rule file in which every rule is commented out."""
    modules: dict[str, tuple[str, ...]] = {}
    for s in suggestions:
        modules.update(s.modules)
    lines = [
        "# Architecture rules proposed by Codegraph. Nothing here is enforced yet.",
        "# To confirm a rule, remove the '# ' in front of its lines. Delete the ones you",
        "# do not want, and any module left unused.",
        f"version: {FORMAT_VERSION}",
        "",
        *dump_modules(modules).splitlines(),
        "",
        "rules:",
    ]
    for s in suggestions:
        # The double ## keeps the explanation a comment when a whole block is uncommented.
        lines += ["", f"  ## {s.explanation}"]
        lines += [f"  # {line}" for line in dump_rule(s.rule).splitlines()]
    return "\n".join(lines) + "\n"


def _write_proposal(path: Path, suggestions: Sequence[Suggestion]) -> None:
    text = _proposal_file(suggestions)
    if load_ruleset(text).rules:
        raise CannotCheck("refusing to write a proposal that would already be enforced")
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        with path.open("x", encoding="utf-8") as file:
            file.write(text)
    except FileExistsError:
        raise CannotCheck(_exists(path)) from None


def _exists(path: Path) -> str:
    return f"{path} already exists and was left alone. Choose another path for --write."


def _run_suggest(args: argparse.Namespace) -> int:
    from app.guardrails.graph import GraphBuilder
    from app.guardrails.snapshot import GitRepository

    if args.write and args.write.exists():
        raise CannotCheck(_exists(args.write))
    with GitRepository(args.repo) as repo:
        builder = GraphBuilder(repo)
        graph = builder.build(args.ref)
        if not graph.files:
            raise CannotCheck("no supported source files at this commit")

        def history() -> Iterator[ImportGraph]:
            for commit in _history_commits(repo, args.ref, args.history):
                yield builder.build(commit)

        suggestions = suggest(graph, history())
    render = report.suggestions_json if args.format == "json" else report.suggestions_text
    sys.stdout.write(render(suggestions))
    if args.write and suggestions:
        _write_proposal(args.write, suggestions)
        print(f"Wrote {args.write}. Every rule in it is commented out.", file=sys.stderr)
    elif args.write:
        print("Nothing to propose, so no file was written.", file=sys.stderr)
    return PASS


# -- check ----------------------------------------------------------------


def _read_text(repo: GitRepository, commit: str, path: str) -> str | None:
    sha = repo.tree(commit).get(path)
    return None if sha is None else _decode(repo.read_blob(sha), path)


def _decode(data: bytes, path: object) -> str:
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise RuleError(f"{path} is not UTF-8 text") from None


def _missing_rules(repo: GitRepository, args: argparse.Namespace, base: str) -> str:
    if args.rules in repo.tree(base) or args.rules in repo.tree(args.base):
        return (
            f"{args.rules} exists on the base but not on the head. "
            "Restore it, or merge the base branch, so that the boundaries can be checked."
        )
    return (
        f"{args.rules} not found. Create one with "
        f"`python -m app.guardrails suggest --write {args.rules}` and commit it."
    )


def _rule_changes(before: RuleSet, after: RuleSet) -> list[str]:
    old, new = ({r.id: r for r in s.rules} for s in (before, after))
    groups = {
        "rules removed": sorted(old.keys() - new.keys()),
        "rules added": sorted(new.keys() - old.keys()),
        "rules edited": sorted(i for i in old.keys() & new.keys() if old[i] != new[i]),
        "modules edited or removed": sorted(
            m for m, globs in before.modules.items() if after.modules.get(m) != globs
        ),
        "paths newly excluded": sorted(set(after.exclude) - set(before.exclude)),
        "paths no longer excluded": sorted(set(before.exclude) - set(after.exclude)),
    }
    return [f"{label}: {', '.join(items)}" for label, items in groups.items() if items]


def _rules_changed_notes(path: str, before: str | None, after: str, ruleset: RuleSet) -> list[str]:
    if before == after:
        return []
    if before is None:
        return [f"This change adds the architecture rules in {path}. Please review them."]
    note = f"This change edits the architecture rules in {path}, and was checked with the edited rules."
    try:
        changes = _rule_changes(load_ruleset(before), ruleset)
    except RuleError:
        return [f"{note} The previous version could not be read, so compare it by hand."]
    # One warning each, so a long list cannot push the others out of view.
    return [note, *(f"Rule file, {change}." for change in changes)]


def _coverage_notes(ruleset: RuleSet, base: ImportGraph, head: ImportGraph) -> list[str]:
    """Rules that check nothing look exactly like rules that pass, so name them."""
    before, now = checked_files(ruleset, base), checked_files(ruleset, head)
    empty = {name for name, count in now.items() if not count}
    if all(
        empty.issuperset(rule.targets) or (rule.sources != (EVERYTHING,) and empty.issuperset(rule.sources))
        for rule in ruleset.rules
    ):
        raise CannotCheck(
            "no rule covers any source file at this commit. Update the paths under `modules`: "
            f"{', '.join(sorted(empty))} matched nothing."
        )
    notes = []
    for name in sorted(empty):
        was = f" It matched {before[name]} before this change." if before[name] else ""
        notes.append(f"Module {name} matches no checked source file, so rules do not cover it.{was}")
    return notes


def _run_check(args: argparse.Namespace) -> int:
    from app.guardrails.graph import GraphBuilder
    from app.guardrails.snapshot import GitRepository

    with GitRepository(args.repo) as repo:
        head = repo.resolve(args.head)
        base = repo.merge_base(args.base, head)
        notes: list[str] = []
        if args.rules_file:
            ruleset = load_ruleset(_decode(args.rules_file.read_bytes(), args.rules_file))
        else:
            text = _read_text(repo, head, args.rules)
            if text is None:
                raise CannotCheck(_missing_rules(repo, args, base))
            ruleset = load_ruleset(text)
            before_text = None
            try:
                before_text = _read_text(repo, base, args.rules)
            except RuleError:
                before_text = ""
            notes += _rules_changed_notes(args.rules, before_text, text, ruleset)
        if not ruleset.rules:
            detail = " ".join(notes)
            raise CannotCheck(f"the rule file has no confirmed rule, so nothing was checked. {detail}")

        builder: GraphBuilder = GraphBuilder(repo)
        base_graph, head_graph = builder.build(base), builder.build(head)
        notes += _coverage_notes(ruleset, base_graph, head_graph)
        result = check(
            ruleset, base_graph, head_graph, repo.renames(base, head), changed=repo.changed(base, head)
        )
    render = {
        "text": report.check_text,
        "markdown": report.check_markdown,
        "json": report.check_json,
    }[args.format]
    sys.stdout.write(render(result, ruleset, notes))
    sys.stdout.flush()
    return PASS if result.passed else VIOLATIONS


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    run = _run_suggest if args.command == "suggest" else _run_check
    try:
        return run(args)
    # Python exits with 1 on an uncaught error, which here would mean "new violations".
    except RuleError as exc:
        message = f"rule file: {exc}"
    except Exception as exc:
        known = isinstance(exc, (CannotCheck, OSError)) or type(exc).__name__ == "GitError"
        message = str(exc) if known else f"internal error: {type(exc).__name__}: {exc}"
    what = "Could not check" if args.command == "check" else "Could not suggest"
    # Markdown or JSON consumers read stdout, so stay silent there and explain on stderr.
    print(f"{what}: {report.one_line(message, limit=2000)}", file=sys.stderr)
    return CANNOT_CHECK
