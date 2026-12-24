"""The names one source file binds, and their compact stored form.

Values are written as short expressions over the names of the file, so that a
file can be described without knowing any other file:

========== ==============================================================
``a.b``    the name ``a`` and its member ``b``
``a()``    what calling ``a`` returns, already awaited
``A{}``    an instance of the type ``A``
``a[]``    a collection of ``a``; ``a[i]`` is one element of a collection
``a<>``    a context manager around ``a``; ``a<as>`` is what entering returns
``@self``  an instance of the enclosing class; ``@class`` is that class and
           ``@super`` its bases; ``A<super>`` is only those after ``A``
``a|b``    either value; known only when both turn out to be the same
``?``      a value the syntax says nothing about
========== ==============================================================
"""

import json
from dataclasses import dataclass
from enum import StrEnum


UNKNOWN = "?"
EITHER = "|"
SELF = "@self"
CLASS = "@class"
SUPER = "@super"
STAR = "*"
"""Binding and import name standing for everything a module offers."""
DEFAULT_EXPORT = "default"
MODULE_EXPORTS = "="
"""Export name for a CommonJS ``module.exports`` value."""

STORED_FORMAT = 2
"""Bump when the stored form changes; other versions are treated as missing."""


class ScopeKind(StrEnum):
    """How names in a scope are reached."""

    MODULE = "m"
    FUNCTION = "f"
    CLASS = "c"
    """Also interfaces, structs and object literals: names are members."""
    NAMESPACE = "n"
    """A TypeScript namespace: names are members, and visible inside it."""


MEMBER_SCOPES = frozenset({ScopeKind.CLASS, ScopeKind.NAMESPACE})
"""Scopes whose names can be read through the name of the scope."""


@dataclass(frozen=True, slots=True)
class ImportSource:
    """The module, and the name in it, that an import refers to.

    ``name`` is ``None`` when the module itself is imported. ``level`` counts
    the leading dots of a relative Python import.
    """

    module: str
    name: str | None = None
    level: int = 0


@dataclass(frozen=True, slots=True)
class Binding:
    """A variable, field, parameter or import, with its value or its source."""

    name: str
    value: str = UNKNOWN
    source: ImportSource | None = None


@dataclass(frozen=True, slots=True)
class FunctionSymbol:
    """A function under the name its scope knows it by.

    ``line`` and ``column`` are the start of the parsed definition and identify
    it within the file. A property is read without being called.
    """

    name: str
    line: int
    column: int
    returns: str = UNKNOWN
    is_property: bool = False


@dataclass(frozen=True, slots=True)
class Scope:
    """One module, function or class body; ``parent`` indexes the file's scopes."""

    kind: ScopeKind
    parent: int | None = None
    name: str = ""
    bases: tuple[str, ...] = ()
    bindings: tuple[Binding, ...] = ()
    functions: tuple[FunctionSymbol, ...] = ()


@dataclass(frozen=True, slots=True)
class FileSymbols:
    """Every scope of one file; the module scope comes first.

    ``family`` groups the languages that can import each other. ``exports``
    lists what a JavaScript module offers, and the ``__all__`` of a Python one.
    """

    family: str = ""
    package: str = ""
    scopes: tuple[Scope, ...] = (Scope(ScopeKind.MODULE),)
    exports: tuple[Binding, ...] = ()


def _encode_binding(binding: Binding) -> list[object]:
    if binding.source is not None:
        source = binding.source
        return [binding.name, source.module, source.name, source.level]
    return [binding.name] if binding.value == UNKNOWN else [binding.name, binding.value]


def _decode_binding(fields: list) -> Binding:
    if len(fields) == 4:
        return Binding(fields[0], source=ImportSource(*fields[1:]))
    return Binding(*fields)


def encode_symbols(symbols: FileSymbols) -> str:
    """Serialize what other files can reach: the module's names and its classes.

    Function bodies are left out, because nothing outside can name their locals.
    """

    kept: dict[int, int] = {}
    scopes = []
    for index, scope in enumerate(symbols.scopes):
        reachable = scope.kind is ScopeKind.MODULE or (
            scope.kind in MEMBER_SCOPES and scope.name and scope.parent in kept
        )
        if not reachable:
            continue
        kept[index] = len(kept)
        scopes.append(
            [
                scope.kind,
                None if scope.parent is None else kept[scope.parent],
                scope.name,
                scope.bases,
                [_encode_binding(binding) for binding in scope.bindings],
                [
                    [item.name, item.line, item.column, item.returns, int(item.is_property)]
                    for item in scope.functions
                ],
            ]
        )
    exports = [_encode_binding(binding) for binding in symbols.exports]
    return json.dumps(
        [STORED_FORMAT, symbols.family, symbols.package, scopes, exports],
        ensure_ascii=False,
        separators=(",", ":"),
    )


def decode_symbols(encoded: object) -> FileSymbols | None:
    """Read stored symbols; missing, malformed and outdated ones give ``None``."""

    if not isinstance(encoded, str):
        return None
    try:
        stored = json.loads(encoded)
        symbols = _decode_file(stored) if stored[0] == STORED_FORMAT else None
    except (ValueError, TypeError, LookupError, RecursionError):
        return None
    return symbols if symbols is not None and symbols.scopes else None


def _decode_file(stored: list) -> FileSymbols:
    _, family, package, scopes, exports = stored
    return FileSymbols(
        family=family,
        package=package,
        scopes=tuple(
            Scope(
                kind=ScopeKind(kind),
                parent=parent,
                name=name,
                bases=tuple(bases),
                bindings=tuple(map(_decode_binding, bindings)),
                functions=tuple(
                    FunctionSymbol(*fields, is_property=bool(is_property))
                    for *fields, is_property in functions
                ),
            )
            for kind, parent, name, bases, bindings, functions in scopes
        ),
        exports=tuple(map(_decode_binding, exports)),
    )
