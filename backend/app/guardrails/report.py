"""Render results for a terminal, a pull request comment, or another program.

Paths, statements and reasons come from the repository under review, so they are treated
as untrusted text: nothing in them may add formatting, ping people or drive a CI runner.
"""

from __future__ import annotations

import json
import re
from collections import Counter, defaultdict
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any

from app.guardrails.check import broken_side
from app.guardrails.model import (
    CheckResult,
    ImportEdge,
    ImportKind,
    Rule,
    RuleSet,
    Suggestion,
    Violation,
)
from app.guardrails.rules import EVERYTHING, dump_rule

# GitHub rejects comments over 65,536 characters. JSON output is never shortened.
MAX_SHOWN = 40
_MAX_TEXT = 200
_MAX_NOTE = 1000  # notes list what changed in the rules, which must stay readable
_ZERO_WIDTH_SPACE = "\u200b"


# -- untrusted text -------------------------------------------------------


def one_line(text: str, limit: int = _MAX_TEXT) -> str:
    """One printable line: no newlines, terminal escapes or undecodable bytes."""
    text = text.encode("utf-8", "replace").decode("utf-8")
    text = " ".join("".join(c if c.isprintable() else " " for c in text).split())
    return text if len(text) <= limit else text[: limit - 3] + "..."


def _md_text(text: str, limit: int = _MAX_TEXT) -> str:
    text = re.sub(r"([\\`*_{}\[\]<>()#+!|~&])", r"\\\1", one_line(text, limit))
    return re.sub(r"([@#])", rf"\1{_ZERO_WIDTH_SPACE}", text)


def _md_code(text: str) -> str:
    text = one_line(text)
    longest = max((len(run) for run in re.findall(r"`+", text)), default=0)
    if not longest:
        return f"`{text}`"
    fence = "`" * (longest + 1)
    return f"{fence} {text} {fence}"


def _count(n: int, noun: str) -> str:
    return f"{n} {noun}" if n == 1 else f"{n} {noun}s"


# -- shared facts ---------------------------------------------------------


@dataclass(frozen=True, slots=True)
class _Finding:
    """One import statement, which may reach several files."""

    violation: Violation
    targets: tuple[str, ...]


def _findings(violations: Sequence[Violation]) -> list[_Finding]:
    grouped: defaultdict[tuple[str, str, int, str], list[Violation]] = defaultdict(list)
    for v in violations:
        grouped[v.rule_id, v.edge.source, v.edge.line, v.edge.statement].append(v)
    return [_Finding(vs[0], tuple(v.edge.target for v in vs)) for vs in grouped.values()]


def _permitted(ruleset: RuleSet, source: str, target: str) -> bool:
    """Whether no rule stops ``source`` from importing ``target``."""
    sides = frozenset({source}), frozenset({target})
    return all(broken_side(rule, *sides) is None for rule in ruleset.rules)


def _direction(ruleset: RuleSet, rule: Rule, v: Violation, quote: Callable[[str], str]) -> str:
    source, target = quote(v.source_module), quote(v.target_module)
    if v.source_module == EVERYTHING:
        if rule.allowed:
            return f"only {', '.join(map(quote, rule.allowed))} may import {target}."
        return f"nothing outside {target} may import it."
    if _permitted(ruleset, v.target_module, v.source_module):
        return f"{target} may import {source}, not the other way round."
    return f"neither {source} nor {target} may import the other."


def _advice(v: Violation, quote: Callable[[str], str]) -> list[str]:
    target = quote(v.target_module)
    here = "this file" if v.source_module == EVERYTHING else quote(v.source_module)
    return [
        f"Move the code that needs {target} to a place that may import it, or",
        f"invert the dependency: let {here} define what it needs and have {target} provide it, or",
        "if the import is intended, ask the team to add an exception under `except`, or change the rule.",
    ]


def _unresolved_note(result: CheckResult) -> str | None:
    n = result.unresolved_in_changed_files
    if not n:
        return None
    verb = "was" if n == 1 else "were"
    return (
        f"{_count(n, 'import')} in changed files could not be resolved to a file and {verb} "
        "not checked."
    )


def _debt_note(result: CheckResult) -> str | None:
    if not result.existing:
        return None
    n = len(result.existing)
    return f"{_count(n, 'import')} already crossed a boundary before this change. Not caused by it."


def _headline(result: CheckResult) -> str:
    if result.passed:
        return "No new boundary violations"
    n = len(_findings(result.introduced))
    return f"{_count(n, 'new import')} {'crosses' if n == 1 else 'cross'} a boundary"


def _by_rule(result: CheckResult, ruleset: RuleSet) -> list[tuple[Rule, list[_Finding]]]:
    rules = {rule.id: rule for rule in ruleset.rules}
    grouped: defaultdict[str, list[_Finding]] = defaultdict(list)
    for finding in _findings(result.introduced)[:MAX_SHOWN]:
        grouped[finding.violation.rule_id].append(finding)
    return [(rules[rule_id], found) for rule_id, found in grouped.items()]


# -- check ----------------------------------------------------------------


def check_text(result: CheckResult, ruleset: RuleSet, notes: Sequence[str] = ()) -> str:
    # Repository text never starts a line: CI runners read "::command" there.
    lines = [f"WARNING: {one_line(note, _MAX_NOTE)}" for note in notes]
    lines += [""] * bool(notes) + [("PASS: " if result.passed else "FAIL: ") + _headline(result)]
    for rule, found in _by_rule(result, ruleset):
        lines += ["", f"Rule: {one_line(rule.id)}"]
        if rule.reason:
            lines.append(f"  Why: {one_line(rule.reason)}")
        for finding in found:
            v = finding.violation
            lines += [
                "",
                f"  At {one_line(v.edge.source)}:{v.edge.line}",
                f"    Import:  {one_line(v.edge.statement)}",
                f"    Reaches: {', '.join(map(one_line, finding.targets))}",
                f"    Allowed: {_direction(ruleset, rule, v, one_line)}",
            ]
        lines += ["", "  What to do:"]
        lines += [f"    - {step}" for step in _advice(found[0].violation, one_line)]
    hidden = len(_findings(result.introduced)) - MAX_SHOWN
    if hidden > 0:
        lines += ["", f"...and {hidden} more. Use --format json for all of them."]
    lines += _footer(result, one_line, bullet="")
    return "\n".join(lines) + "\n"


def _footer(result: CheckResult, quote: Callable[[str], str], bullet: str) -> list[str]:
    lines = []
    if debt := _debt_note(result):
        per_rule = Counter(v.rule_id for v in result.existing)
        lines.append(f"{debt} By rule: {', '.join(f'{quote(r)} {n}' for r, n in sorted(per_rule.items()))}.")
    if result.resolved:
        verb = "is" if len(result.resolved) == 1 else "are"
        lines.append(f"{_count(len(result.resolved), 'earlier violation')} {verb} gone. Thank you.")
    if unresolved := _unresolved_note(result):
        lines.append(unresolved)
    return ["", *(bullet + line for line in lines)] if lines else []


def check_markdown(result: CheckResult, ruleset: RuleSet, notes: Sequence[str] = ()) -> str:
    lines = [f"### Architecture check: {_headline(result).lower()}"]
    for note in notes:
        lines += ["", "> [!WARNING]", f"> {_md_text(note, _MAX_NOTE)}"]
    for rule, found in _by_rule(result, ruleset):
        lines += ["", f"#### Rule {_md_code(rule.id)}"]
        if rule.reason:
            lines += ["", f"Why: {_md_text(rule.reason)}"]
        lines.append("")
        for finding in found:
            v = finding.violation
            lines += [
                f"- {_md_code(f'{v.edge.source}:{v.edge.line}')}",
                f"  - Import: {_md_code(v.edge.statement)}",
                f"  - Reaches: {', '.join(map(_md_code, finding.targets))}",
                f"  - Allowed: {_direction(ruleset, rule, v, _md_code)}",
            ]
        lines += ["", "What to do:", ""]
        lines += [f"- {step}" for step in _advice(found[0].violation, _md_code)]
    hidden = len(_findings(result.introduced)) - MAX_SHOWN
    if hidden > 0:
        lines += ["", f"...and {hidden} more. The JSON output lists all of them."]
    lines += _footer(result, _md_code, bullet="- ")
    return "\n".join(lines) + "\n"


def _edge_data(edge: ImportEdge) -> dict[str, Any]:
    return {
        "source": edge.source,
        "line": edge.line,
        "target": edge.target,
        "statement": edge.statement,
        "type_only": edge.kind is ImportKind.TYPE_ONLY,
    }


def _violation_data(v: Violation) -> dict[str, Any]:
    modules = {"source_module": v.source_module, "target_module": v.target_module}
    return {"rule": v.rule_id, **_edge_data(v.edge), **modules}


def _json(data: object) -> str:
    # ASCII output also keeps undecodable path bytes intact.
    return json.dumps(data, indent=2) + "\n"


def check_json(result: CheckResult, ruleset: RuleSet, notes: Sequence[str] = ()) -> str:
    return _json(
        {
            "passed": result.passed,
            "warnings": list(notes),
            "introduced": [_violation_data(v) for v in result.introduced],
            "existing": [_violation_data(v) for v in result.existing],
            "resolved": [_violation_data(v) for v in result.resolved],
            "unresolved_in_changed_files": result.unresolved_in_changed_files,
            "rules": {rule.id: rule.reason for rule in ruleset.rules},
        }
    )


# -- suggestions ----------------------------------------------------------


def _suggestion_yaml(s: Suggestion) -> list[str]:
    return dump_rule(s.rule).splitlines()


def suggestions_text(suggestions: Sequence[Suggestion]) -> str:
    if not suggestions:
        return "No boundary in this repository is clear enough to propose.\n"
    lines = ["Boundaries this code already keeps. Nothing is enforced until someone confirms it."]
    for i, s in enumerate(suggestions, 1):
        lines += ["", f"{i}. {one_line(s.rule.id)}", f"   {s.explanation}"]
        for edge in s.violations[:5]:
            lines.append(f"   Existing: {one_line(edge.source)}:{edge.line} -> {one_line(edge.target)}")
        if len(s.violations) > 5:
            lines.append(f"   ...and {len(s.violations) - 5} more existing imports.")
        lines += ["", *("     " + line for line in _suggestion_yaml(s))]
        lines += ["     modules:"]
        lines += [f"       {name}: {', '.join(globs)}" for name, globs in s.modules.items()]
    return "\n".join(lines) + "\n"


def suggestions_markdown(suggestions: Sequence[Suggestion]) -> str:
    if not suggestions:
        return "No boundary in this repository is clear enough to propose.\n"
    lines = ["### Proposed boundaries", "", "Nothing is enforced until someone confirms it."]
    for s in suggestions:
        lines += ["", f"#### {_md_code(s.rule.id)}", "", _md_text(s.explanation, _MAX_NOTE)]
        if s.violations:
            lines += ["", "Existing imports that cross it:", ""]
            lines += [
                f"- {_md_code(f'{e.source}:{e.line}')} to {_md_code(e.target)}"
                for e in s.violations[:MAX_SHOWN]
            ]
    return "\n".join(lines) + "\n"


def suggestions_json(suggestions: Sequence[Suggestion]) -> str:
    return _json(
        {
            "suggestions": [
                {
                    "id": s.rule.id,
                    "from": list(s.rule.sources),
                    "to": list(s.rule.targets),
                    "reason": s.rule.reason,
                    "modules": {name: list(globs) for name, globs in s.modules.items()},
                    "explanation": s.explanation,
                    "supporting_files": s.supporting_imports,
                    "existing_violations": [_edge_data(e) for e in s.violations],
                    "history_checked": s.history_checked,
                    "score": s.score,
                }
                for s in suggestions
            ]
        }
    )
