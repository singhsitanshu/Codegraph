"""Shared vocabulary for the guardrails engine.

Every path is repository-relative POSIX. All values are immutable, and every
collection that reaches output is sorted, so identical inputs give identical output.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Protocol


class ImportKind(StrEnum):
    RUNTIME = "runtime"
    TYPE_ONLY = "type_only"  # erased or never executed, e.g. TYPE_CHECKING, `import type`


@dataclass(frozen=True, slots=True)
class RawImport:
    """One import as written. ``specifier`` and ``names`` are language specific."""

    specifier: str
    line: int  # 1-based
    statement: str  # source text, whitespace collapsed
    names: tuple[str, ...] = ()
    level: int = 0  # leading dots of a Python relative import
    kind: ImportKind = ImportKind.RUNTIME


@dataclass(frozen=True, slots=True)
class FileFacts:
    """Everything learned from one file's bytes alone. Cached by blob, not by path."""

    imports: tuple[RawImport, ...] = ()
    package: str | None = None  # declared package (Java, Go)
    generated: bool = False  # the file says it is generated


class ResolutionStatus(StrEnum):
    INTERNAL = "internal"
    EXTERNAL = "external"  # certainly outside the repository
    UNRESOLVED = "unresolved"  # missing or ambiguous; never a violation


@dataclass(frozen=True, slots=True)
class Resolution:
    """``targets`` are files, or a directory where the language imports packages (Go)."""

    status: ResolutionStatus
    targets: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class ResolverContext:
    """Read-only view of one repository snapshot offered to language adapters."""

    paths: frozenset[str]  # every tracked file
    read: Callable[[str], bytes]
    facts: Callable[[str], FileFacts]  # parsed facts for a supported source file


class Resolver(Protocol):
    def resolve(self, source_path: str, raw: RawImport) -> Resolution: ...


class LanguageAdapter(Protocol):
    """One language family. ``extract`` must be pure in (extension, source)."""

    name: str
    extensions: frozenset[str]
    config_names: frozenset[str]  # basenames whose content affects resolution

    def extract(self, extension: str, source: bytes) -> FileFacts: ...

    def resolver(self, context: ResolverContext) -> Resolver: ...


@dataclass(frozen=True, slots=True, order=True)
class ImportEdge:
    source: str
    target: str
    line: int
    statement: str
    kind: ImportKind = ImportKind.RUNTIME


@dataclass(frozen=True, slots=True)
class ImportGraph:
    """All resolved internal imports at one commit. ``edges`` is sorted."""

    commit: str
    files: frozenset[str]  # supported source files, generated ones included
    edges: tuple[ImportEdge, ...]
    generated: frozenset[str] = frozenset()
    unresolved: tuple[tuple[str, RawImport], ...] = ()
    external_count: int = 0


@dataclass(frozen=True, slots=True)
class Exemption:
    """A stated exception to a rule. Both sides are globs."""

    source: str
    target: str
    reason: str = ""


@dataclass(frozen=True, slots=True)
class Rule:
    """Files in ``sources`` must not import files in ``targets``.

    A file may belong to several modules. An edge breaks the rule when its source is
    in ``sources`` and in none of ``targets``, and its target is in ``targets``.
    ``sources == ("*",)`` means every file outside ``targets`` and ``allowed``.
    """

    id: str
    sources: tuple[str, ...]
    targets: tuple[str, ...]
    reason: str = ""
    allowed: tuple[str, ...] = ()  # modules exempt from a "*" rule
    exemptions: tuple[Exemption, ...] = ()
    include_type_only: bool = False


@dataclass(frozen=True, slots=True)
class RuleSet:
    modules: dict[str, tuple[str, ...]]  # name -> path globs
    rules: tuple[Rule, ...]
    exclude: tuple[str, ...] = ()  # neither side of an excluded file is checked


@dataclass(frozen=True, slots=True, order=True)
class Violation:
    rule_id: str
    edge: ImportEdge
    source_module: str
    target_module: str


@dataclass(frozen=True, slots=True)
class CheckResult:
    """See ``check.check`` for what counts as introduced. ``introduced`` decides the verdict. ``existing`` is debt, for information."""

    introduced: tuple[Violation, ...]
    existing: tuple[Violation, ...]
    resolved: tuple[Violation, ...] = ()  # present in base, gone in head
    unresolved_in_changed_files: int = 0

    @property
    def passed(self) -> bool:
        return not self.introduced


@dataclass(frozen=True, slots=True)
class Suggestion:
    """A proposed rule with the evidence a person needs to accept or reject it."""

    rule: Rule
    modules: dict[str, tuple[str, ...]]
    explanation: str
    supporting_imports: int  # distinct files importing the allowed way round
    violations: tuple[ImportEdge, ...] = ()  # what breaks it today
    history_checked: int = 0  # past snapshots in which it was tested
    score: float = field(default=0.0)
