"""Render results for a terminal, a pull request comment, or another program.

Paths, statements and reasons come from the repository under review, so they are treated
as untrusted text: nothing in them may add formatting, ping people or drive a CI runner.
"""

from __future__ import annotations

import json
import posixpath
import re
import shlex
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any

from app.guardrails.model import (
    CheckResult,
    ImportEdge,
    ImportKind,
    Mode,
    Note,
    NotedImport,
    Suggestion,
)
from app.guardrails.rules import EVERYTHING, dump_exemption, dump_rule

JSON_VERSION = 1

# For people only. JSON output is never shortened.
MAX_SHOWN = 40
MAX_IMPORTS = 3  # of one note, which has to be understood at a glance
_MAX_WARNINGS = 10
# GitHub rejects comments over 65,536 characters. This leaves room for a caller's header.
MAX_COMMENT = 60_000
_MAX_TEXT = 200
_MAX_NOTE = 1000  # notes list what changed in the rules, which must stay readable
_ZERO_WIDTH_SPACE = "\u200b"
_EXCEPTION = "If this one is fine, add it under `except` of the rule:"

Quote = Callable[[str], str]  # makes repository text safe to show in one format


# -- untrusted text -------------------------------------------------------


def one_line(text: str, limit: int = _MAX_TEXT) -> str:
    """One printable line: no newlines, terminal escapes or undecodable bytes."""
    text = text.encode("utf-8", "replace").decode("utf-8")
    text = " ".join("".join(c if c.isprintable() else " " for c in text).split())
    return text if len(text) <= limit else text[: limit - 3] + "..."


def _md_text(text: str, limit: int = _MAX_TEXT) -> str:
    text = re.sub(r"([\\`*_{}\[\]<>()#+!|~&])", r"\\\1", one_line(text, limit))
    return re.sub(r"([@#])", rf"\1{_ZERO_WIDTH_SPACE}", text)


def _md_code(text: str, limit: int = _MAX_TEXT) -> str:
    text = one_line(text, limit)
    longest = max((len(run) for run in re.findall(r"`+", text)), default=0)
    if not longest:
        return f"`{text}`"
    fence = "`" * (longest + 1)
    return f"{fence} {text} {fence}"


def _count(n: int, one: str, many: str | None = None) -> str:
    return f"{n} {one}" if n == 1 else f"{n} {many or one + 's'}"


def _json(data: object) -> str:
    # ASCII output also keeps undecodable path bytes intact.
    return json.dumps(data, indent=2) + "\n"


# -- what to say ----------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Context:
    """What the notes rest on, beyond the comparison itself."""

    confirmed: bool = True  # False: derived from the code, nobody agreed to them
    rules_path: str = ".codegraph/architecture.yml"
    rules_checked: int = 1
    base: str = ""
    head: str = ""
    warnings: tuple[str, ...] = ()  # caused by this change, such as edited rules
    remarks: tuple[str, ...] = ()  # true regardless of this change


def status(result: CheckResult) -> str:
    if result.blocked:
        return "block"
    return "advise" if result.notes else "pass"


def has_something_to_say(result: CheckResult, context: Context) -> bool:
    """Whether a comment on the pull request would be worth reading."""
    return bool(result.notes or context.warnings)


def _summary(note: Note, quote: Quote) -> str:
    """One neutral sentence on what the change makes depend on what."""
    target = quote(note.target_module)
    if note.source_module == EVERYTHING:
        way = f"of {target} from outside it"
    else:
        way = f"from {quote(note.source_module)} to {target}"
    moved = sum(bool(i.moved) for i in note.imports)
    added = len(note.imports) - moved
    if not added:
        return f"{_count(moved, 'existing import')} {way} now {'crosses' if moved == 1 else 'cross'} a boundary."
    if note.first:
        what = "the first import" if added == 1 else f"the first {added} imports"
    else:
        what = "an import" if added == 1 else f"{added} imports"
    also = ""
    if moved:
        also = f", and {_count(moved, 'existing import')} now {'crosses' if moved == 1 else 'cross'} too"
    outside = " outside tests" if note.tests_did else ""
    return f"This adds {what} {way}{outside}{also}."


def _evidence(note: Note, quote: Quote) -> str:
    """Why it stood out, in numbers taken from the code just before the change."""
    target = quote(note.target_module)
    if note.source_module == EVERYTHING:
        but = " except tests" if note.tests_did else ""
        return f"Before this change nothing outside {target}{but} imported it." if note.first else ""
    source = quote(note.source_module)
    parts = []
    if note.opposite_files:
        verb = "imports" if note.opposite_files == 1 else "import"
        parts.append(f"{_count(note.opposite_files, 'file')} in {target} {verb} {source}")
    if note.first:
        but = " except tests" if note.tests_did else ""
        parts.append(f"before this change nothing in {source}{but} imported {target}")
    text = "; ".join(parts)
    if text:
        text = f"{text[0].upper()}{text[1:]}."
    if note.loop:
        text += " The two now depend on each other."
    return text.strip()


def _moved(moved: Sequence[tuple[str, str]], quote: Quote) -> str:
    moves = " and ".join(
        f"{quote(posixpath.basename(new))} moved from {quote(old)} to {quote(new)}"
        for old, new in moved
    )
    return f"an existing import now crosses because {moves}"


def _details(item: NotedImport, quote: Quote) -> list[str]:
    details = [_moved(item.moved, quote)] if item.moved else []
    if item.returned:
        back = "a file it reaches" if len(item.targets) > 1 else quote(item.targets[0])
        details.append(f"{back} imports this file back, so the two form a loop")
    return details


def _rule_line(note: Note, plain: Quote, quote: Quote) -> str:
    verb = "blocks" if note.rule.mode is Mode.BLOCK else "watches"
    line = f"The rule {quote(note.rule.id)} {verb} this direction."
    return f"{line} {plain(note.rule.reason)}" if note.rule.reason else line


def _exception(note: Note) -> str:
    edge = note.imports[0].edge
    # Go imports a directory, not a file.
    target = f"{edge.target}/**" if edge.source.endswith(".go") else edge.target
    return dump_exemption(edge.source, target)


def _closing(result: CheckResult, context: Context, quote: Quote) -> list[str]:
    lines = []
    path = quote(context.rules_path)
    if any(note.rule.mode is Mode.ADVISE for note in result.notes):
        lines.append("If this is intended, there is nothing to do: once merged, it is not mentioned again.")
        if context.confirmed:
            lines.append(f"To stop it from happening, set `mode: block` on the rule in {path}.")
        else:
            lines.append(
                "Nobody has confirmed these boundaries; they were read from the code before this "
                f"change. To choose which ones count, run {quote(_confirm_command(context.rules_path))}, "
                f"uncomment the ones you want and commit {path}."
            )
    if n := result.unresolved_in_changed_files:
        lines.append(
            f"{_count(n, 'import')} in changed files could not be resolved to a file and "
            f"{'was' if n == 1 else 'were'} not checked."
        )
    return lines


def _confirm_command(path: str) -> str:
    return f"python -m app.guardrails suggest --write {shlex.quote(path)}"


def _headline(result: CheckResult, context: Context) -> str:
    if result.blocked:
        blocking = sum(n.rule.mode is Mode.BLOCK for n in result.notes)
        return f"{_count(blocking, 'boundary', 'boundaries')} crossed that the team chose to block"
    if result.notes:
        return f"{_count(len(result.notes), 'note')} for the reviewer. The change may be fine as it is"
    if not context.rules_checked:
        return "no boundary to compare against, so nothing was looked at"
    return "nothing to point out"


# -- check ----------------------------------------------------------------


def check_text(result: CheckResult, context: Context = Context()) -> str:
    def quote(text: str) -> str:
        return f"`{one_line(text)}`"

    def long(text: str) -> str:
        return one_line(text, _MAX_NOTE)

    # Repository text never starts a line: CI runners read "::command" there.
    lines = [f"Please look: {long(w)}" for w in context.warnings]
    lines += [f"Remark: {long(r)}" for r in context.remarks]
    lines += [""] * bool(lines) + [f"Architecture: {_headline(result, context)}."]
    for note in result.notes[:MAX_SHOWN]:
        blocked = "Blocked: " if note.rule.mode is Mode.BLOCK else ""
        lines += ["", f"{blocked}{_summary(note, quote)}"]
        for item in note.imports[:MAX_IMPORTS]:
            lines.append(f"  At {one_line(item.edge.source)}:{item.edge.line}")
            lines.append(f"    Import: {one_line(item.edge.statement)}")
            lines += [f"    Note:   {detail}" for detail in _details(item, one_line)]
        if len(note.imports) > MAX_IMPORTS:
            lines.append(f"  ...and {len(note.imports) - MAX_IMPORTS} more.")
        if evidence := _evidence(note, quote):
            lines.append(f"  {evidence}")
        if context.confirmed:
            lines.append(f"  {_rule_line(note, long, quote)}")
        if note.rule.mode is Mode.BLOCK:
            lines.append(f"  {_EXCEPTION} {long(_exception(note))}")
    if len(result.notes) > MAX_SHOWN:
        lines += ["", f"...and {len(result.notes) - MAX_SHOWN} more notes. --format json lists all."]
    if closing := _closing(result, context, quote):
        lines += ["", *closing]
    return "\n".join(lines) + "\n"


def _note_markdown(note: Note, context: Context) -> str:
    blocked = "Blocked: " if note.rule.mode is Mode.BLOCK else ""
    lines = [f"**{blocked}{_summary(note, _md_code)}**", ""]
    for item in note.imports[:MAX_IMPORTS]:
        where = _md_code(f"{item.edge.source}:{item.edge.line}")
        lines.append(f"- {where}: {_md_code(item.edge.statement)}")
        lines += [f"  - {detail}" for detail in _details(item, _md_code)]
    if len(note.imports) > MAX_IMPORTS:
        lines.append(f"- ...and {len(note.imports) - MAX_IMPORTS} more")
    if evidence := _evidence(note, _md_code):
        lines += ["", evidence]
    if context.confirmed:
        lines += ["", _rule_line(note, lambda text: _md_text(text, _MAX_NOTE), _md_code)]
    if note.rule.mode is Mode.BLOCK:
        lines += ["", f"{_EXCEPTION} {_md_code(_exception(note), _MAX_NOTE)}"]
    return "\n".join(lines)


def check_markdown(result: CheckResult, context: Context = Context()) -> str:
    """A pull request comment, or an empty string when there is nothing worth one."""
    if not has_something_to_say(result, context):
        return ""
    top = [f"### Architecture: {_headline(result, context)}"]
    top += [f"> [!IMPORTANT]\n> {_md_text(w, _MAX_NOTE)}" for w in context.warnings[:_MAX_WARNINGS]]
    if len(context.warnings) > _MAX_WARNINGS:
        top.append(f"...and {len(context.warnings) - _MAX_WARNINGS} more points like these.")
    end = ["\n".join(f"- {line}" for line in _closing(result, context, _md_code))]

    # Whole notes are dropped, never cut, so no code span or list is left open.
    size = sum(len(block) + 2 for block in top + end)
    shown: list[str] = []
    for note in result.notes[:MAX_SHOWN]:
        block = _note_markdown(note, context)
        size += len(block) + 2
        if size > MAX_COMMENT:
            break
        shown.append(block)
    if hidden := len(result.notes) - len(shown):
        shown.append(f"...and {_count(hidden, 'more note')}. The JSON output lists all of them.")
    return "\n\n".join(block for block in top + shown + end if block) + "\n"


def _note_data(note: Note) -> dict[str, Any]:
    return {
        "mode": note.rule.mode.value,
        "rule": note.rule.id,
        "reason": note.rule.reason,
        "from": note.source_module,
        "to": note.target_module,
        "summary": _summary(note, lambda text: f"`{one_line(text)}`"),
        "first": note.first,
        "tests_did_before": note.tests_did,
        "evidence": _evidence(note, lambda text: f"`{one_line(text)}`"),
        "opposite_files": note.opposite_files,
        "loop": note.loop,
        "imports": [
            {
                "path": item.edge.source,
                "line": item.edge.line,
                "statement": item.edge.statement,
                "targets": list(item.targets),
                "type_only": item.edge.kind is ImportKind.TYPE_ONLY,
                "moved": [{"from": old, "to": new} for old, new in item.moved],
                "returned": item.returned,
            }
            for item in note.imports
        ],
    }


def check_json(result: CheckResult, context: Context = Context()) -> str:
    """The contract with other programs. Keys may be added; bump JSON_VERSION to change one.

    ``status`` is pass, advise or block. ``comment`` tells whether there is anything worth
    posting. ``rules_checked`` is 0 when the code offered no boundary to compare against.
    """
    return _json(
        {
            "version": JSON_VERSION,
            "status": status(result),
            "comment": has_something_to_say(result, context),
            "confirmed": context.confirmed,
            "rules_checked": context.rules_checked,
            "base": context.base,
            "head": context.head,
            "warnings": list(context.warnings),
            "remarks": list(context.remarks),
            "notes": [_note_data(note) for note in result.notes],
            "existing_crossings": len(result.existing),
            "removed_crossings": len(result.resolved),
            "unresolved_in_changed_files": result.unresolved_in_changed_files,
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


def _edge_data(edge: ImportEdge) -> dict[str, Any]:
    return {
        "source": edge.source,
        "line": edge.line,
        "target": edge.target,
        "statement": edge.statement,
        "type_only": edge.kind is ImportKind.TYPE_ONLY,
    }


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
