"""``python -m app.guardrails suggest|check``.

``check`` advises. It exits with 1 only when a rule the team marked ``mode: block`` is newly
crossed, with 0 otherwise, and with 2 when it could not check. In that last case standard
output stays empty, so it cannot be mistaken for a clean result.
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING

from app.guardrails import report
from app.guardrails.check import check, checked_files
from app.guardrails.model import CheckResult, ImportGraph, Mode, RuleSet, Suggestion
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

PASS, BLOCKED, CANNOT_CHECK = 0, 1, 2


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
        help="point out imports that newly cross a boundary",
        description="Compares commits; uncommitted changes are not looked at. Exits with 1 only "
        "if a rule with `mode: block` is newly crossed, and with 2 if it could not check. "
        "Markdown output is empty when there is nothing to say.",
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
    verify.add_argument(
        "--confirmed-only", action="store_true",
        help="without a confirmed rule, stop with exit code 2 instead of advising on "
        "boundaries read from the code",
    )
    verify.add_argument("--format", choices=("text", "markdown", "json"), default="text")
    return parser


def _non_negative(text: str) -> int:
    value = int(text)
    if value < 0:
        raise ValueError(text)
    return value


# -- suggest --------------------------------------------------------------


def history_commits(repo: GitRepository, ref: str, wanted: int) -> list[str]:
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
        "# Architecture rules proposed by Codegraph. Nobody has confirmed them yet.",
        "# To confirm a rule, remove the '# ' in front of its lines. Delete the ones you",
        "# do not want, and any module left unused.",
        "# A confirmed rule adds a note to the first change that crosses it. Add `mode: block`",
        "# to a rule to make the check fail on every new crossing instead.",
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


def _proposals(
    repo: GitRepository, builder: GraphBuilder, ref: str, wanted: int
) -> tuple[Suggestion, ...]:
    earlier = (builder.build(commit) for commit in history_commits(repo, ref, wanted))
    return suggest(builder.build(ref), earlier)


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
        suggestions = _proposals(repo, builder, args.ref, args.history)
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
    return None if sha is None else _decode(repo.read_blob(sha), f"{path} at {commit[:10]}")


def _decode(data: bytes, path: object) -> str:
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise RuleError(f"{path} is not UTF-8 text") from None


def _blocking(ruleset: RuleSet) -> RuleSet:
    return replace(ruleset, rules=tuple(r for r in ruleset.rules if r.mode is Mode.BLOCK))


def _rule_changes(before: RuleSet, after: RuleSet) -> list[str]:
    old, new = ({r.id: r for r in s.rules} for s in (before, after))
    still_blocking = {r.id for r in _blocking(after).rules}
    groups = {
        "rules that no longer block": sorted({r.id for r in _blocking(before).rules} - still_blocking),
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


@dataclass(frozen=True, slots=True)
class _Rules:
    """Which rules apply, and what the change did to them."""

    current: RuleSet | None  # None: nothing confirmed
    previous: RuleSet | None = None  # only if the change edits the rule file
    warnings: tuple[str, ...] = ()


def _find_rules(repo: GitRepository, args: argparse.Namespace, base: str, head: str) -> _Rules:
    if args.rules_file:
        ruleset = load_ruleset(_decode(args.rules_file.read_bytes(), args.rules_file))
        return _Rules(ruleset if ruleset.rules else None)

    path = args.rules
    after = _read_text(repo, head, path)
    try:
        before = _read_text(repo, base, path)
    except RuleError:
        before = "[unreadable"  # dealt with below, like any other broken version
    if before is None and after is None:
        # A branch older than the rule file would otherwise be judged as if it had none.
        before = after = _read_text(repo, args.base, path)
    current = load_ruleset(after) if after is not None else None
    if current and not current.rules:
        current = None
    if before == after:
        return _Rules(current)
    if before is None:
        added = f"This change adds the architecture rules in {path}. Please review them."
        return _Rules(current, None, (added,))

    try:
        previous = load_ruleset(before)
    except RuleError as exc:
        if current is None:
            raise RuleError(f"{path} is gone or empty, and its version on the base is broken: {exc}") from exc
        warning = f"This change edits {path}. The previous version could not be read, so compare it by hand."
        return _Rules(current, None, (warning,))
    if current is None:
        what = "removes" if after is None else "leaves no confirmed rule in"
        if _blocking(previous).rules:
            ids = ", ".join(r.id for r in _blocking(previous).rules)
            raise CannotCheck(
                f"this change {what} {path}, which has rules that block ({ids}). Restore them, or "
                "first change them to `mode: advise` in a change of its own."
            )
        gone = (f"This change {what} {path}.",) if previous.rules else ()
        return _Rules(None, None, gone)
    warning = f"This change edits the architecture rules in {path}, and was checked with the edited rules."
    # One warning each, so a long list cannot push the others out of view.
    changes = (f"Rule file, {change}." for change in _rule_changes(previous, current))
    return _Rules(current, previous, (warning, *changes))


def _coverage(
    ruleset: RuleSet, base: ImportGraph, head: ImportGraph
) -> tuple[list[str], list[str]]:
    """Modules that match nothing, as (caused by this change, true before it as well).

    Rules that look at nothing are otherwise indistinguishable from rules that are kept.
    """
    before, now = checked_files(ruleset, base), checked_files(ruleset, head)
    caused, standing = [], []
    for name in (n for n, count in now.items() if not count):
        text = f"Module {name} matches no source file, so its rules do not look at anything."
        if before[name]:
            caused.append(f"{text} It matched {before[name]} before this change.")
        else:
            standing.append(text)
    return caused, standing


def _covers_nothing(ruleset: RuleSet, head: ImportGraph) -> bool:
    empty = {name for name, count in checked_files(ruleset, head).items() if not count}
    return all(
        empty.issuperset(rule.targets)
        or (rule.sources != (EVERYTHING,) and empty.issuperset(rule.sources))
        for rule in ruleset.rules
    )


def _no_longer_blocked(
    previous: RuleSet, base: ImportGraph, head: ImportGraph, renames: dict[str, str], result: CheckResult
) -> list[str]:
    """New imports the old blocking rules would have stopped. Editing a rule must not hide them."""
    stopped = {
        (i.edge.source, target)
        for note in result.notes if note.rule.mode is Mode.BLOCK
        for i in note.imports for target in i.targets
    }
    missed: dict[str, list[str]] = {}
    for v in check(_blocking(previous), base, head, renames).introduced:
        if (v.edge.source, v.edge.target) not in stopped:
            missed.setdefault(v.rule_id, []).append(f"{v.edge.source}:{v.edge.line}")
    return [
        f"Before this change edited it, the rule {rule_id} would have blocked "
        f"{', '.join(places[:3])}{f' and {len(places) - 3} more' if len(places) > 3 else ''}."
        for rule_id, places in missed.items()
    ]


def propose(
    repo: GitRepository, builder: GraphBuilder, commit: str, history: int = DEFAULT_HISTORY
) -> RuleSet:
    """The boundaries ``check`` advises on while nobody has confirmed any."""
    suggestions = _proposals(repo, builder, commit, history)
    modules = {name: globs for s in suggestions for name, globs in s.modules.items()}
    # The note gives fresher evidence than a reason written when the rule was proposed.
    return RuleSet(modules, tuple(replace(s.rule, reason="") for s in suggestions))


def advise(
    repo: GitRepository,
    builder: GraphBuilder,
    base: str,
    head: str,
    ruleset: RuleSet | None = None,
    *,
    base_ruleset: RuleSet | None = None,
) -> CheckResult:
    """Compare two commits exactly as ``check`` does; ``.notes`` is what it would say.

    Without a ``ruleset`` the boundaries are proposed from ``base``: never from ``head``, or
    a change could argue its own imports into the pattern. Proposing takes far longer than
    comparing, so a caller with many changes should pass the result of ``propose`` instead.
    """
    if ruleset is None:
        ruleset = propose(repo, builder, base)
    return check(
        ruleset,
        builder.build(base),
        builder.build(head),
        repo.renames(base, head),
        changed=repo.changed(base, head),
        base_ruleset=base_ruleset,
    )


def _run_check(args: argparse.Namespace) -> int:
    from app.guardrails.graph import GraphBuilder
    from app.guardrails.snapshot import GitRepository

    with GitRepository(args.repo) as repo:
        head = repo.resolve(args.head)
        base = repo.merge_base(args.base, head)
        rules = _find_rules(repo, args, base, head)
        if rules.current is None and args.confirmed_only:
            raise CannotCheck("there is no confirmed rule, and --confirmed-only was given")

        builder = GraphBuilder(repo)
        base_graph, head_graph = builder.build(base), builder.build(head)
        warnings, remarks = list(rules.warnings), []
        if rules.current is None:
            ruleset = propose(repo, builder, base)
            if ruleset.rules:
                remarks.append("There are no confirmed rules, so boundaries were read from the code.")
            else:
                remarks.append("There are no confirmed rules, and the code shows no clear boundary.")
        else:
            ruleset = rules.current
            if _covers_nothing(ruleset, head_graph):
                raise CannotCheck(
                    "no rule covers any source file at this commit. Update the paths under `modules`."
                )
        caused, standing = _coverage(ruleset, base_graph, head_graph)
        # Nobody wrote the modules of a proposal, so nobody needs to repair them.
        (warnings if rules.current else remarks).extend(caused)
        remarks += standing

        result = advise(repo, builder, base, head, ruleset, base_ruleset=rules.previous)
        if rules.previous:
            renames = repo.renames(base, head)
            warnings += _no_longer_blocked(rules.previous, base_graph, head_graph, renames, result)
    context = report.Context(
        confirmed=rules.current is not None,
        rules_path=str(args.rules_file or args.rules),
        rules_checked=len(ruleset.rules),
        base=base,
        head=head,
        warnings=tuple(warnings),
        remarks=tuple(remarks),
    )
    render = {
        "text": report.check_text,
        "markdown": report.check_markdown,
        "json": report.check_json,
    }[args.format]
    sys.stdout.write(render(result, context))
    sys.stdout.flush()
    return BLOCKED if result.blocked else PASS


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    run = _run_suggest if args.command == "suggest" else _run_check
    try:
        return run(args)
    # Python exits with 1 on an uncaught error, which here would mean "blocked".
    except RuleError as exc:
        message = f"rule file: {exc}"
    except Exception as exc:
        known = isinstance(exc, (CannotCheck, OSError)) or type(exc).__name__ == "GitError"
        message = str(exc) if known else f"internal error: {type(exc).__name__}: {exc}"
    what = "Could not check" if args.command == "check" else "Could not suggest"
    # Markdown or JSON consumers read stdout, so stay silent there and explain on stderr.
    print(f"{what}: {report.one_line(message, limit=2000)}", file=sys.stderr)
    return CANNOT_CHECK
