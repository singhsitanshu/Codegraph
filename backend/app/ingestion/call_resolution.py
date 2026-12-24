"""Resolve call sites to the function definitions they are proven to reach.

A call resolves through visible scopes, imports, or a receiver whose type is
known. The same name existing elsewhere is never evidence: when the syntax
does not say what is called, nothing is returned. Everything about unchanged
files comes from their stored symbols, so nothing here touches the database.
"""

import re
from collections import Counter
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass, field, replace
from functools import lru_cache
from typing import Any

from app.ingestion.module_resolution import (
    GoPackages,
    JavaScriptModules,
    PythonModule,
    PythonModules,
)
from app.parsing.parse_results import CallSite
from app.parsing.symbols.records import (
    CLASS,
    DEFAULT_EXPORT,
    EITHER,
    MEMBER_SCOPES,
    MODULE_EXPORTS,
    SELF,
    STAR,
    SUPER,
    Binding,
    FileSymbols,
    FunctionSymbol,
    ImportSource,
    ScopeKind,
)


# What a CALLS edge was resolved from.
LEXICAL_SCOPE = "lexical_scope"
"""A visible name, or a member of the class around the call through ``self``."""
IMPORT = "import"
"""A name imported from another file, or a member of an imported module."""
PACKAGE = "package"
"""A name shared by the files of one Go package."""
RECEIVER_TYPE = "receiver_type"
"""A method of the class the receiver is known to be, or of its bases."""

MAX_RESOLUTION_DEPTH = 40
"""Longest chain of names, members and return values followed for one call."""
MAX_BASE_CLASSES = 200

_GO_MAJOR_VERSION = re.compile(r"/v[0-9]+$")
_TOKEN = re.compile(r"\.?[@\w$]+|\(\)|\{\}|\[\]|\[i\]|<>|<as>|<super>")


@lru_cache(maxsize=65536)
def _tokens(expression: str) -> tuple[str, ...]:
    tokens = tuple(_TOKEN.findall(expression))
    return tokens if "".join(tokens) == expression else ()


@dataclass(frozen=True, slots=True)
class _Module:
    """An imported Python module, JavaScript file or Go package directory."""

    family: str
    location: PythonModule | str


@dataclass(frozen=True, slots=True)
class _Class:
    """A class, as the scopes (file, index) that hold its members.

    Only Go types have several: their methods may be spread over a package.
    """

    scopes: tuple[tuple[str, int], ...]


@dataclass(frozen=True, slots=True)
class _Instance:
    type: _Class


@dataclass(frozen=True, slots=True)
class _Super:
    """The bases of ``type`` that come after ``after``, as ``super()`` sees them."""

    type: _Class
    after: _Class


@dataclass(frozen=True, slots=True)
class _Definition:
    """A function and the scope, by file and index, that names it."""

    file: str
    scope: int
    symbol: FunctionSymbol


@dataclass(frozen=True, slots=True)
class _Function:
    """Same-named definitions, and the class they were looked up on."""

    definitions: tuple[_Definition, ...]
    owner: _Class | None = None


@dataclass(frozen=True, slots=True)
class _Collection:
    element: Any


@dataclass(frozen=True, slots=True)
class _ContextManager:
    entered: Any


type _Value = (
    _Module | _Class | _Instance | _Super | _Function | _Collection | _ContextManager | None
)
"""What an expression denotes; ``None`` when that is unknown."""


@dataclass(slots=True)
class _Names:
    """The names of one scope, indexed for lookup."""

    bindings: dict[str, Binding] = field(default_factory=dict)
    stars: list[ImportSource] = field(default_factory=list)
    functions: dict[str, list[FunctionSymbol]] = field(default_factory=dict)
    classes: dict[str, list[int]] = field(default_factory=dict)

    def __contains__(self, name: str) -> bool:
        return name in self.bindings or name in self.functions or name in self.classes


class _Endless(Exception):
    """A value depends on itself, or on too long a chain of other values."""


class CallResolver:
    """Resolve the calls of one repository from the symbols of all its files."""

    def __init__(
        self,
        symbols: Mapping[str, FileSymbols],
        definitions: Iterable[Mapping[str, Any]],
        repository: str,
    ) -> None:
        """Index ``symbols`` by file path and ``definitions`` by position."""

        self._symbols = symbols
        self._entity_ids = {
            (item["file_path"], item["start_line"], item["start_column"]): item["entity_id"]
            for item in definitions
        }
        self._python = PythonModules(symbols)
        self._javascript = JavaScriptModules(symbols)
        self._go = GoPackages(symbols, repository)
        self._names: dict[str, list[_Names]] = {}
        # Go and Java files see the names of their package without importing them.
        self._go_packages: dict[str, set[str]] = {}
        self._go_declarations: dict[tuple[str, str], dict[str, list[str]]] = {}
        self._java_classes: dict[tuple[str, str], list[_Class]] = {}
        for path, file in symbols.items():
            if file.family == "go":
                self._go_packages.setdefault(path.rpartition("/")[0], set()).add(file.package)
        for path, file in symbols.items():
            if file.family == "go":
                self._index_go_file(path)
            elif file.family == "java":
                for name, indexes in self._file_names(path)[0].classes.items():
                    self._java_classes.setdefault((_java_package(path, file), name), []).extend(
                        _Class(((path, index),)) for index in indexes
                    )
        # Each result comes with the length of the longest chain it depends on.
        self._results: dict[tuple, tuple[Any, int]] = {}
        self._pending: dict[tuple, int] = {}

    def resolve(self, file_path: str, call: CallSite) -> tuple[list[str], str]:
        """Return the IDs ``call`` may refer to and the evidence for them.

        No ID means that nothing in the repository is known to be called;
        several mean that same-named definitions could not be told apart.
        """

        if call.receiver is None:
            target, evidence = self._visible(file_path, call.scope, call.name, calling=True)
        else:
            receiver = self._evaluate(call.receiver, file_path, call.scope)
            target = self._member(receiver, call.name, calling=True)
            evidence = IMPORT if isinstance(receiver, _Module) else RECEIVER_TYPE
            if isinstance(target, _Function) and self._is_own_member(file_path, call, target):
                evidence = LEXICAL_SCOPE
        if isinstance(target, _Module):
            target = self._common_js_export(target)
        if not isinstance(target, _Function):
            return [], evidence
        found = (
            self._entity_ids.get((item.file, item.symbol.line, item.symbol.column))
            for item in target.definitions
        )
        return list(dict.fromkeys(entity_id for entity_id in found if entity_id)), evidence

    def _is_own_member(self, file_path: str, call: CallSite, target: _Function) -> bool:
        """Tell whether ``self.name()`` stays in the class written around the call."""

        receiver = call.receiver or ""
        value = receiver
        for index in self._enclosing(file_path, call.scope):
            binding = self._file_names(file_path)[index].bindings.get(receiver)
            if binding is not None:
                value = binding.value
                break
        own_class = self._enclosing_class(file_path, call.scope)
        return (
            value in (SELF, CLASS)
            and own_class is not None
            and all((item.file, item.scope) in own_class.scopes for item in target.definitions)
        )

    # Expressions

    def _evaluate(
        self, expression: str, file: str, scope: int, instance: _Class | None = None
    ) -> _Value:
        """Evaluate an expression of ``records`` where ``scope`` is visible.

        ``instance`` is the class ``@self`` stands for outside a class body.
        """

        if EITHER in expression:
            found = {
                self._evaluate(item, file, scope, instance) for item in expression.split(EITHER)
            }
            return found.pop() if len(found) == 1 else None
        tokens = _tokens(expression)
        if not tokens:
            return None
        root = tokens[0]
        calling = tokens[1:2] == ("()",)
        value: _Value
        if root in (SELF, CLASS, SUPER):
            owner = None if root == SUPER else instance
            owner = owner or self._enclosing_class(file, scope)
            if owner is None:
                return None
            value = owner
            if root != CLASS:
                value = _Instance(owner) if root == SELF else _Super(owner, owner)
        else:
            value, _ = self._visible(file, scope, root, calling)
        for index, token in enumerate(tokens[1:], start=1):
            if value is None:
                return None
            calling = tokens[index + 1 : index + 2] == ("()",)
            if token == "<super>":
                owner = self._enclosing_class(file, scope)
                known = owner is not None and isinstance(value, _Class)
                value = _Super(owner, value) if known else None
            else:
                value = self._apply(value, token, calling)
        return value

    def _apply(self, value: _Value, token: str, calling: bool) -> _Value:
        match token:
            case "()":
                return self._called(value)
            case "{}":
                return _Instance(value) if isinstance(value, _Class) else None
            case "[]":
                return _Collection(value)
            case "[i]":
                return value.element if isinstance(value, _Collection) else None
            case "<>":
                return _ContextManager(value)
            case "<as>":
                return self._entered(value)
        return self._member(value, token.removeprefix("."), calling)

    def _called(self, value: _Value) -> _Value:
        """Return what calling ``value`` yields."""

        if isinstance(value, _Module):
            value = self._common_js_export(value)
        if isinstance(value, _Class):
            return _Instance(value)
        if not isinstance(value, _Function):
            return None
        returned = {item.symbol.returns for item in value.definitions}
        if len(returned) != 1:
            return None
        (expression,) = returned
        file, scope = value.definitions[0].file, value.definitions[0].scope
        if value.owner is not None:
            scope = self._scope_around_members(file, scope)
        return self._guarded(
            ("returns", value), lambda: self._evaluate(expression, file, scope, value.owner)
        )

    def _scope_around_members(self, file: str, scope: int) -> int:
        """Return where the types in a class body are looked up.

        Only Java sees the members of the class itself there.
        """

        if self._symbols[file].family == "java":
            return scope
        return self._symbols[file].scopes[scope].parent or 0

    def _entered(self, value: _Value) -> _Value:
        """Return what ``with value as name`` binds."""

        if isinstance(value, _ContextManager):
            return value.entered
        if isinstance(value, _Instance):
            for method in ("__enter__", "__aenter__"):
                enter = self._member(value, method, calling=True)
                if enter is not None:
                    return self._called(enter)
        return None

    def _guarded(self, key: tuple, compute: Callable[[], Any]) -> Any:
        """Compute a value once; it is unknown when the chain behind it is endless.

        That is a property of the value alone: everything that leads into a cycle,
        or needs more than ``MAX_RESOLUTION_DEPTH`` steps, is unknown wherever the
        evaluation started. The order of the calls therefore never matters.
        """

        depth = len(self._pending)
        value, length = self._results.get(key, (None, 0))
        if not length:
            if key in self._pending:
                # Whatever is being computed leads here, so none of it can end.
                endless = (None, MAX_RESOLUTION_DEPTH + 1)
                self._results.update(dict.fromkeys(self._pending, endless))
                raise _Endless
            if depth == MAX_RESOLUTION_DEPTH:
                raise _Endless
            self._pending[key] = 0
            try:
                value = compute()
                length = self._pending[key] + 1
            except _Endless:
                if depth:
                    raise
                value, length = None, MAX_RESOLUTION_DEPTH + 1
            finally:
                del self._pending[key]
            self._results[key] = value, length
        if depth:
            if depth + length > MAX_RESOLUTION_DEPTH:
                raise _Endless
            outer = next(reversed(self._pending))
            self._pending[outer] = max(self._pending[outer], length)
        return value

    # Visible names

    def _index_go_file(self, path: str) -> None:
        directory, package = path.rpartition("/")[0], self._symbols[path].package
        declarations = self._go_declarations.setdefault((directory, package), {})
        names = self._file_names(path)[0]
        declared = [name for name, binding in names.bindings.items() if binding.source is None]
        for name in dict.fromkeys([*declared, *names.functions, *names.classes]):
            declarations.setdefault(name, []).append(path)

    def _file_names(self, file: str) -> list[_Names]:
        names = self._names.get(file)
        if names is None:
            scopes = self._symbols[file].scopes
            names = self._names[file] = [_Names() for _ in scopes]
            for index, scope in enumerate(scopes):
                for binding in scope.bindings:
                    if binding.name == STAR and binding.source is not None:
                        names[index].stars.append(binding.source)
                    else:
                        name = self._go_import_name(file, binding) or binding.name
                        names[index].bindings[name] = binding
                for function in scope.functions:
                    names[index].functions.setdefault(function.name, []).append(function)
                if scope.kind in MEMBER_SCOPES and scope.name and scope.parent is not None:
                    names[scope.parent].classes.setdefault(scope.name, []).append(index)
        return names

    def _go_import_name(self, file: str, binding: Binding) -> str | None:
        """Name an unaliased Go import, which is stored under its path."""

        source = binding.source
        if source is None or source.module != binding.name or self._symbols[file].family != "go":
            return None
        directory = self._go.find(source.module)
        package = None if directory is None else self._go_package(directory)
        return package or _GO_MAJOR_VERSION.sub("", source.module).rpartition("/")[2]

    def _go_package(self, directory: str) -> str | None:
        """Return the package that importing ``directory`` gives."""

        packages = {
            package
            for package in self._go_packages.get(directory, ())
            if package != "main" and not package.endswith("_test")
        }
        return packages.pop() if len(packages) == 1 else None

    def _enclosing(self, file: str, scope: int) -> Iterator[int]:
        """Yield ``scope`` and the scopes around it, innermost first."""

        current: int | None = scope
        while current is not None:
            yield current
            current = self._symbols[file].scopes[current].parent

    def _enclosing_class(self, file: str, scope: int) -> _Class | None:
        for index in self._enclosing(file, scope):
            if self._symbols[file].scopes[index].kind is ScopeKind.CLASS:
                return _Class(((file, index),))
        return None

    def _visible(self, file: str, scope: int, name: str, calling: bool) -> tuple[_Value, str]:
        """Look a bare name up from ``scope`` outwards; the first scope with it wins."""

        family = self._symbols[file].family
        for index in self._enclosing(file, scope):
            if index == 0:
                break
            declared = self._declared(file, index, name, calling)
            if self._symbols[file].scopes[index].kind is not ScopeKind.CLASS:
                if declared is not None:
                    binding = declared[0]
                    imported = binding is not None and binding.source is not None
                    evidence = IMPORT if imported else LEXICAL_SCOPE
                    return self._named(file, index, name, calling), evidence
            elif family == "java":  # elsewhere members need an explicit receiver
                value = self._class_member(_Class(((file, index),)), name, calling)
                if declared is not None or value is not None:
                    return value, RECEIVER_TYPE if declared is None else LEXICAL_SCOPE
        names = self._file_names(file)[0]
        binding = names.bindings.get(name)
        if binding is not None and binding.source is not None:
            return self._named(file, 0, name, calling), IMPORT
        if family == "go":
            package = (file.rpartition("/")[0], self._symbols[file].package)
            if name in self._go_declarations[package]:
                evidence = LEXICAL_SCOPE if name in names else PACKAGE
                return self._go_member(package, name), evidence
        elif self._declared(file, 0, name, calling) is not None:
            return self._named(file, 0, name, calling), LEXICAL_SCOPE
        if family == "java" and not calling:
            package_class = self._java_class(_java_package(file, self._symbols[file]), name)
            if package_class is not None:
                return package_class, PACKAGE
        return self._star_imported(file, name, calling), IMPORT

    def _named(self, file: str, scope: int, name: str, calling: bool) -> _Value:
        """Return what ``name`` is bound to in one scope."""

        return self._guarded(
            ("name", file, scope, name, calling),
            lambda: self._compute_named(file, scope, name, calling),
        )

    def _declared(
        self, file: str, scope: int, name: str, calling: bool
    ) -> tuple[Binding | None, list[FunctionSymbol], list[int]] | None:
        """Return the variable, functions and classes called ``name`` in one scope.

        Java keeps methods apart from variables and types, so there ``calling``
        decides which of them the name can mean.
        """

        names = self._file_names(file)[scope]
        binding = names.bindings.get(name)
        functions = names.functions.get(name, [])
        classes = names.classes.get(name, [])
        if self._symbols[file].family == "java":
            if not calling:
                functions = []
            else:
                classes = []
                if binding is not None and binding.source is None:
                    binding = None
        if binding is None and not functions and not classes:
            return None
        return binding, functions, classes

    def _compute_named(self, file: str, scope: int, name: str, calling: bool) -> _Value:
        declared = self._declared(file, scope, name, calling)
        if declared is None:
            return None
        binding, functions, classes = declared
        if (binding is not None) + bool(functions) + len(classes) != 1:
            return None
        if functions:
            return _Function(tuple(_Definition(file, scope, item) for item in functions))
        if classes:
            return _Class(((file, classes[0]),))
        if binding.source is not None:
            return self._imported(file, binding.source, calling)
        return self._evaluate(binding.value, file, scope)

    def _star_imported(self, file: str, name: str, calling: bool) -> _Value:
        """Return the one thing that ``import *`` or ``export *`` offers as ``name``."""

        return self._guarded(
            ("star", file, name, calling),
            lambda: self._compute_star_imported(file, name, calling),
        )

    def _compute_star_imported(self, file: str, name: str, calling: bool) -> _Value:
        """Search the modules that ``file`` reaches through stars, each once.

        A module that has the name hides the ones behind it.
        """

        found: set[_Value] = set()  # also None, for a name bound to something unknown
        files, seen = [file], {file}
        while files:
            current = files.pop()
            for source in self._stars(current):
                source = replace(source, name=name)
                location = self._location(current, source)
                behind = location.file if isinstance(location, PythonModule) else location
                if behind not in self._symbols or self._is_common_js(behind):
                    value = self._imported(current, source, calling)
                    if value is not None:
                        found.add(value)
                elif behind not in seen:
                    seen.add(behind)
                    if self._offers(behind, name):
                        found.add(self._imported(current, source, calling))
                    elif not self._hides(behind, name):
                        files.append(behind)
        return found.pop() if len(found) == 1 else None

    def _stars(self, file: str) -> list[ImportSource]:
        if self._symbols[file].family != "javascript":
            return self._file_names(file)[0].stars
        return [
            item.source
            for item in self._symbols[file].exports
            if item.name == STAR and item.source is not None
        ]

    def _offers(self, file: str, name: str) -> bool:
        """Tell whether ``file`` itself gives ``name`` to a star import."""

        if self._symbols[file].family == "javascript":
            return any(item.name == name for item in self._symbols[file].exports)
        return name in self._file_names(file)[0] and not self._hides(file, name)

    def _hides(self, file: str, name: str) -> bool:
        """Tell whether a Python file keeps ``name`` from star imports."""

        if self._symbols[file].family != "python":
            return False
        exports = {item.name for item in self._symbols[file].exports}
        return name not in exports if exports and STAR not in exports else name.startswith("_")

    # Imports

    def _imported(self, file: str, source: ImportSource, calling: bool) -> _Value:
        """Return what an import in ``file`` binds."""

        family = self._symbols[file].family
        if family == "java":
            return self._java_imported(source, calling)
        location = self._location(file, source)
        if location is None:
            return None
        module = _Module(family, location)
        if source.name is None:
            return module
        if isinstance(location, PythonModule) and location.file == file:
            # ``from . import name`` in a package's own __init__.
            submodule = self._python.submodule(location, source.name)
            if submodule is not None:
                return _Module(family, submodule)
        return self._module_member(module, source.name, calling)

    def _location(self, file: str, source: ImportSource) -> PythonModule | str | None:
        """Return the module, file or package directory that an import refers to."""

        match self._symbols[file].family:
            case "python":
                location = self._python.find(file, source.module, source.level)
                if location is not None and source.level == 0:
                    location = self._unless_third_party(location, source.module)
                return location
            case "javascript":
                return self._javascript.find(file, source.module)
            case "go":
                return self._go.find(source.module)
        return None

    def _unless_third_party(self, location: PythonModule, module: str) -> PythonModule | None:
        """Reject a file that itself imports ``module``: that one is installed."""

        if location.file is None or "." in module:
            return location
        imported = (binding.source for binding in self._symbols[location.file].scopes[0].bindings)
        itself = any(
            source is not None and not source.level and source.module.partition(".")[0] == module
            for source in imported
        )
        return None if itself and location.directory is None else location

    def _module_member(self, module: _Module, name: str, calling: bool) -> _Value:
        return self._guarded(
            ("module", module, name, calling),
            lambda: self._compute_module_member(module, name, calling),
        )

    def _compute_module_member(self, module: _Module, name: str, calling: bool) -> _Value:
        location = module.location
        if isinstance(location, PythonModule):
            if location.file is not None:
                if name in self._file_names(location.file)[0]:
                    return self._named(location.file, 0, name, calling)
                found = self._star_imported(location.file, name, calling)
                if found is not None:
                    return found
            submodule = self._python.submodule(location, name)
            return None if submodule is None else _Module(module.family, submodule)
        if module.family == "go":
            package = self._go_package(location)
            if package is None or not name[:1].isupper():
                return None
            return self._go_member((location, package), name)
        return self._javascript_export(module, location, name, calling)

    def _javascript_export(
        self, module: _Module, file: str, name: str, calling: bool
    ) -> _Value:
        exports = {item for item in self._symbols[file].exports if item.name == name}
        if exports:
            export = exports.pop()
            if exports:
                return None
            if export.source is not None:
                return self._imported(file, export.source, calling)
            return self._evaluate(export.value, file, 0)
        if self._is_common_js(file):
            exported = self._common_js_export(module)
            return exported if name == DEFAULT_EXPORT else self._member(exported, name, calling)
        if name == DEFAULT_EXPORT:  # never re-exported by ``export *``
            return None
        return self._star_imported(file, name, calling)

    def _is_common_js(self, file: str) -> bool:
        """Tell whether ``file`` assigns ``module.exports``."""

        return any(item.name == MODULE_EXPORTS for item in self._symbols[file].exports)

    def _common_js_export(self, module: _Module) -> _Value:
        """Return the value of ``module.exports``."""

        if not isinstance(module.location, str) or module.family != "javascript":
            return None
        values = {
            item.value
            for item in self._symbols[module.location].exports
            if item.name == MODULE_EXPORTS
        }
        if len(values) != 1:
            return None
        return self._evaluate(values.pop(), module.location, 0)

    def _java_imported(self, source: ImportSource, calling: bool) -> _Value:
        """Resolve ``import a.B``, ``import a.B.C`` and ``import static a.B.c``."""

        name = source.name or ""
        owner = self._java_qualified_class(source.module)
        if owner is not None:
            return self._member(owner, name, calling)
        return None if calling else self._java_class(source.module, name)

    def _java_class(self, package: str, name: str) -> _Class | None:
        classes = self._java_classes.get((package, name), ())
        return classes[0] if len(classes) == 1 else None

    def _java_qualified_class(self, name: str) -> _Class | None:
        parts = name.split(".")
        for split in range(len(parts) - 1, 0, -1):
            found: _Value = self._java_class(".".join(parts[:split]), parts[split])
            for nested in parts[split + 1 :]:
                found = self._member(found, nested, calling=False)
            if isinstance(found, _Class):
                return found
        return None

    # Go packages

    def _go_member(self, package: tuple[str, str], name: str) -> _Value:
        return self._guarded(
            ("package", package, name), lambda: self._compute_go_member(package, name)
        )

    def _compute_go_member(self, package: tuple[str, str], name: str) -> _Value:
        files = self._go_declarations.get(package, {}).get(name, [])
        classes: list[tuple[str, int]] = []
        definitions: list[_Definition] = []
        for file in files:
            names = self._file_names(file)[0]
            classes.extend((file, index) for index in names.classes.get(name, ()))
            definitions.extend(
                _Definition(file, 0, item) for item in names.functions.get(name, ())
            )
        if classes:
            return None if definitions else _Class(tuple(classes))
        if definitions:
            return _Function(tuple(definitions))
        return self._named(files[0], 0, name, True) if len(files) == 1 else None

    # Members

    def _member(self, value: _Value, name: str, calling: bool) -> _Value:
        """Return ``value.name``."""

        if isinstance(value, _Module):
            return self._module_member(value, name, calling)
        if isinstance(value, _Super):
            return self._class_member(value.type, name, calling, value.after)
        if isinstance(value, _Instance):
            value = value.type
        if isinstance(value, _Class):
            return self._class_member(value, name, calling)
        return None

    def _class_member(
        self, owner: _Class, name: str, calling: bool, after: _Class | None = None
    ) -> _Value:
        return self._guarded(
            ("member", owner, name, calling, after),
            lambda: self._compute_class_member(owner, name, calling, after),
        )

    def _compute_class_member(
        self, owner: _Class, name: str, calling: bool, after: _Class | None
    ) -> _Value:
        if self._symbols[owner.scopes[0][0]].family == "go":
            return self._promoted_member(owner, name, calling)
        order = self._linearized(owner)
        if after is not None:
            order = order[order.index(after) + 1 :] if after in order else []
        for base in order:
            if base is None:
                return None  # the unknown base may define the name itself
            if self._has_member(base, name, calling):
                return self._member_of(base, name, calling, owner)
        return None

    def _promoted_member(self, owner: _Class, name: str, calling: bool) -> _Value:
        """Return the Go member at the shallowest depth, if there is only one."""

        level: list[_Class | None] = [owner]
        seen: set[_Class | None] = {owner}
        while level and None not in level:
            found = [base for base in level if self._has_member(base, name, calling)]
            if found:
                return self._member_of(found[0], name, calling, owner) if len(found) == 1 else None
            embedded = Counter(
                item for base in level for item in self._direct_bases(base) if item not in seen
            )
            # A type embedded twice at one depth conflicts with itself.
            level = [base for base, count in embedded.items() for _ in range(min(count, 2))]
            seen.update(level)
            if len(seen) > MAX_BASE_CLASSES:
                break
        return None

    def _has_member(self, owner: _Class, name: str, calling: bool) -> bool:
        return any(
            self._declared(file, scope, name, calling) is not None for file, scope in owner.scopes
        )

    def _member_of(self, base: _Class, name: str, calling: bool, owner: _Class) -> _Value:
        """Return a member written in ``base``, as seen on ``owner``."""

        found = [
            self._own_member(file, scope, name, calling, owner)
            for file, scope in base.scopes
            if self._declared(file, scope, name, calling) is not None
        ]
        if len(found) > 1 and all(isinstance(item, _Function) for item in found):
            return _Function(sum((item.definitions for item in found), ()), owner)
        return found[0] if len(found) == 1 else None

    def _own_member(
        self, file: str, scope: int, name: str, calling: bool, owner: _Class
    ) -> _Value:
        """Return a member written in one class body, as seen on ``owner``."""

        binding, functions, classes = self._declared(file, scope, name, calling) or (None, [], [])
        if functions and binding is None and not classes:
            definitions = tuple(_Definition(file, scope, item) for item in functions)
            method = _Function(definitions, owner)
            is_property = all(item.is_property for item in functions)
            return self._called(method) if is_property else method
        if binding is None or binding.source is not None or functions or classes:
            return self._named(file, scope, name, calling)
        around = self._scope_around_members(file, scope)
        value = self._evaluate(binding.value, file, around, owner)
        if self._symbols[file].family == "python" and isinstance(value, _Instance):
            if self._class_member(value.type, "__get__", calling=True) is not None:
                return None  # a descriptor is not what reading the attribute gives
        return value

    def _linearized(self, owner: _Class) -> list[_Class | None]:
        """Return ``owner`` and its bases in lookup order; ``None`` is an unknown base."""

        return self._guarded(("bases", owner), lambda: self._compute_linearized(owner))

    def _compute_linearized(self, owner: _Class) -> list[_Class | None]:
        order: dict[_Class | None, None] = {}
        stack: list[tuple[_Class | None, frozenset[_Class]]] = [(owner, frozenset())]
        for _ in range(MAX_BASE_CLASSES):
            if not stack:
                break
            current, path = stack.pop()
            if current in path:
                continue
            if current is None:
                order.setdefault(None)
                continue
            # A shared base comes after every class that extends it.
            order.pop(current, None)
            order[current] = None
            stack.extend(
                (base, path | {current}) for base in reversed(self._direct_bases(current))
            )
        else:
            order[None] = None
        return list(order)

    def _direct_bases(self, owner: _Class) -> list[_Class | None]:
        bases: list[_Class | None] = []
        for file, index in owner.scopes:
            scope = self._symbols[file].scopes[index]
            for expression in scope.bases:
                base = self._evaluate(expression, file, scope.parent or 0)
                bases.append(base if isinstance(base, _Class) else None)
        return bases


def _java_package(path: str, symbols: FileSymbols) -> str:
    """Return the key of a file's package; an unnamed one is its directory."""

    return symbols.package or f"{path.rpartition('/')[0]}/"
