"""Shared syntax walk that collects the scopes and names of one file."""

import re
from collections.abc import Callable, Iterable, Iterator, Mapping, Set
from dataclasses import dataclass, replace
from typing import ClassVar

from tree_sitter import Node

from app.parsing.symbols.records import (
    CLASS,
    EITHER,
    SELF,
    STAR,
    UNKNOWN,
    Binding,
    FileSymbols,
    FunctionSymbol,
    ImportSource,
    Scope,
    ScopeKind,
)


NO_VALUE = ""
"""Value of ``x = None``: it neither tells the type nor contradicts another value."""
MAX_EXPRESSION_LINKS = 32
MAX_INLINED_LOCALS = 8
MAX_ALTERNATIVES = 4

_ROOT = re.compile(r"[\w$]+")
_TYPE_PARAMETER = re.compile(r"\W*(\w+)")


class _OpenScope:
    """A scope whose names are still being collected."""

    def __init__(
        self,
        kind: ScopeKind,
        parent: int | None,
        name: str,
        bases: Iterable[str],
        is_block: bool = False,
    ) -> None:
        self.kind = kind
        self.is_block = is_block
        self.parent = parent
        self.name = name
        self.bases = list(bases)
        self.sources: dict[str, list[ImportSource]] = {}
        self.values: dict[str, list[str]] = {}
        self.declared: dict[str, list[str]] = {}
        self.stars: list[Binding] = []
        self.functions: list[tuple[FunctionSymbol, int]] = []
        self.definitions: set[str] = set()
        self.type_parameters: set[str] = set()
        self.returns: list[tuple[str, int]] = []
        self.generator = False

    def binds(self, name: str) -> bool:
        return (
            name in self.values
            or name in self.declared
            or name in self.sources
            or name in self.definitions
        )

    def binding(self, name: str) -> Binding | None:
        """Merge every binding of ``name`` into one."""

        sources = set(self.sources.get(name, ()))
        values = set(self.declared.get(name) or self.values.get(name, ()))
        if not sources and not values:
            return None
        if len(sources) == 1 and not values - {NO_VALUE}:
            return Binding(name, source=sources.pop())
        return Binding(name) if sources else Binding(name, _either(values))


@dataclass(frozen=True, slots=True)
class LexicalNodes:
    """Nodes used to collect lexical context during the symbol walk."""

    calls: frozenset[str]
    anonymous_functions: frozenset[str]
    scopes: frozenset[str]
    scope_name_fields: tuple[str, ...]
    definitions: Set[int]
    """IDs of the captured definitions."""
    bodies: Mapping[int, int]
    """The definition that each captured body belongs to, by node ID."""
    variables: Set[int]
    """IDs of the nodes that declare variables or anchor their scope lookup."""
    dependent_variables: Set[int]
    """IDs of the nodes that make a variable's value depend on its group."""
    local_scopes: frozenset[str]
    class_bodies: frozenset[str]
    variable_scopes: frozenset[str]
    """Scopes that name variables, including the ones that name functions."""
    variable_groups: frozenset[str]
    variable_statements: frozenset[str]

    def inside(self, names: tuple[str, ...], scope: Node) -> tuple[str, ...]:
        """Add the name of ``scope``, if it has one, to the names around it."""

        for field in self.scope_name_fields:
            name = scope.child_by_field_name(field)
            if name is not None:
                return (*names, text(name))
        return names


@dataclass(frozen=True, slots=True)
class VariableContext:
    """What encloses a node outside of any code that runs locally."""

    names: tuple[str, ...] = ()
    is_attribute: bool = False
    group: Node | None = None

    def inside(self, node: Node, lexical: LexicalNodes) -> "VariableContext | None":
        """Return the context of the children of ``node``, or ``None`` if they are local."""

        kind = node.type
        if kind in lexical.local_scopes:
            return None
        return VariableContext(
            lexical.inside(self.names, node) if kind in lexical.variable_scopes else self.names,
            self.is_attribute or kind in lexical.class_bodies,
            node if kind in lexical.variable_groups else self.group,
        )


class SymbolReader:
    """Walk one file's syntax tree and describe the names it binds.

    Subclasses register a method per node type in ``visitors``. A visitor gets
    the node and the scope around it and returns the scope of its children, or
    ``None`` when that is unchanged.
    """

    family: ClassVar[str]
    visitors: ClassVar[dict[str, Callable]]

    def __init__(self, root: Node, lexical: LexicalNodes) -> None:
        self.package = ""
        self.exports: list[Binding] = []
        self._scopes = [_OpenScope(ScopeKind.MODULE, None, "", ())]
        self._scope_of_call: dict[int, int] = {}
        self.owner_of_call: dict[int, int | None] = {}
        self.enclosing_names: dict[int, tuple[str, ...]] = {}
        self.variable_contexts: dict[int, VariableContext] = {}
        """The context of each requested variable node that is not local."""
        self.variable_statements: dict[int, Node] = {}
        """The whole statement around those nodes."""
        self.dependent_groups: set[int] = set()
        self._class_nodes: dict[tuple[int, str], int] = {}
        # Members and globals written inside a function, described by its locals.
        self._outer_values: list[tuple[int, str, str, int, bool]] = []
        self._reassigned: list[tuple[int, str, str]] = []

        # Carry lexical context down the tree because Tree-sitter finds parents
        # by searching from the root.
        variable_kinds = (
            lexical.local_scopes
            | lexical.class_bodies
            | lexical.variable_scopes
            | lexical.variable_groups
        )
        stack: list[
            tuple[Node, int, int | None, tuple[str, ...], VariableContext | None, str, Node]
        ] = [(root, 0, None, (), VariableContext(), "", root)]
        while stack:
            node, scope, owner, names, variable, parent_kind, statement = stack.pop()
            kind = node.type
            node_id = node.id
            visit = self.visitors.get(kind)
            if visit is not None:
                inner = visit(self, node, scope)
                if inner is not None:
                    scope = inner
            owner = lexical.bodies.get(node_id, owner)
            if kind in lexical.calls:
                self._scope_of_call[node_id] = scope
                self.owner_of_call[node_id] = owner
            if node_id in lexical.definitions:
                self.enclosing_names[node_id] = names
            if kind in lexical.anonymous_functions:
                # A captured body inside this boundary can establish a new owner.
                owner = None
            if kind in lexical.scopes:
                names = lexical.inside(names, node)
            if variable is not None:
                # ``a = b = 1`` nests one assignment in another; keep all of it.
                if parent_kind != kind and parent_kind not in lexical.variable_statements:
                    statement = node
                if node_id in lexical.variables:
                    self.variable_contexts[node_id] = variable
                    self.variable_statements[node_id] = statement
                if node_id in lexical.dependent_variables and variable.group is not None:
                    self.dependent_groups.add(variable.group.id)
                if kind in variable_kinds:
                    variable = variable.inside(node, lexical)
            for child in reversed(node.children):
                stack.append((child, scope, owner, names, variable, kind, statement))
        self.symbols = self._finish()

    def scope_of_call(self, call: Node) -> int:
        """Return the index of the innermost scope around a call node."""

        return self._scope_of_call[call.id]

    def receiver(self, member: Node) -> Node | None:
        """Return the owner node of a member access, or ``None`` for a bare name."""

        step = self.expression_step(member)
        return None if isinstance(step, str) else step[0]

    def expression(self, node: Node | None) -> str:
        """Describe a value expression in the notation of ``records``."""

        pending, values = [node], set()
        while pending:
            if len(pending) + len(values) > MAX_ALTERNATIVES:
                return UNKNOWN
            node = pending.pop()
            alternatives = [] if node is None else self.alternatives(node)
            if alternatives:
                pending.extend(alternatives)
            else:
                values.add(self._single_expression(node))
        return values.pop() if len(values) == 1 else _either(values)

    def alternatives(self, node: Node) -> list[Node | None]:
        """Return the operands that ``node`` takes its value from, such as ``a or b``."""

        return []

    def _single_expression(self, node: Node | None) -> str:
        links: list[str] = []
        for _ in range(MAX_EXPRESSION_LINKS):
            if node is None:
                break
            step = self.expression_step(node)
            if isinstance(step, str):
                if step == UNKNOWN:
                    break
                return step + "".join(reversed(links))
            node, link = step
            links.append(link)
        return UNKNOWN

    def expression_step(self, node: Node) -> str | tuple[Node | None, str]:
        """Return a finished expression, or an inner node and the link after it."""

        raise NotImplementedError

    # Collecting

    def open_scope(
        self, kind: ScopeKind, parent: int, name: str = "", bases: Iterable[str] = ()
    ) -> int:
        self._scopes.append(_OpenScope(kind, parent, name, bases))
        if name:
            self._scopes[parent].definitions.add(name)
        return len(self._scopes) - 1

    def open_block(self, parent: int) -> int:
        """Open a scope for names that end before the function around them does."""

        self._scopes.append(_OpenScope(ScopeKind.FUNCTION, parent, "", (), is_block=True))
        return len(self._scopes) - 1

    def outside_blocks(self, scope: int) -> int:
        """Return the function, class or module scope that ``scope`` is part of."""

        while self._scopes[scope].is_block:
            scope = self._scopes[scope].parent or 0
        return scope

    def add_type_parameters(self, scope: int, parameters: Node | None) -> None:
        """Keep type parameters from being taken for classes of the same name."""

        for parameter in parameters.named_children if parameters is not None else ():
            names = parameter.children_by_field_name("name") or [parameter]
            matches = (_TYPE_PARAMETER.match(text(name)) for name in names)
            self._scopes[scope].type_parameters.update(match[1] for match in matches if match)

    def _names_type_parameter(self, value: str, scope: int) -> bool:
        roots = _roots(value)
        current: int | None = scope
        while roots and current is not None:
            if not roots.isdisjoint(self._scopes[current].type_parameters):
                return True
            current = self._scopes[current].parent
        return False

    def uses_name_of(self, scope: int, value: str) -> bool:
        """Tell whether ``value`` starts at a name that ``scope`` itself binds."""

        return any(map(self._scopes[scope].binds, _roots(value)))

    def class_scope(self, parent: int, name: str) -> int:
        """Return the one scope that collects the members of type ``name``."""

        key = (parent, name)
        if key not in self._class_nodes:
            self._class_nodes[key] = self.open_scope(ScopeKind.CLASS, parent, name)
        return self._class_nodes[key]

    def add_base(self, scope: int, base: str) -> None:
        self._scopes[scope].bases.append(base)

    def is_class(self, scope: int) -> bool:
        return self._scopes[scope].kind is ScopeKind.CLASS

    def bind(self, scope: int, name: str, value: str = UNKNOWN, declared: bool = False) -> None:
        """Bind a variable; a ``declared`` type outranks the values assigned to it."""

        if value.startswith(UNKNOWN) or self._names_type_parameter(value, scope):
            value = UNKNOWN
        owner = self._scopes[scope]
        target = owner.declared if declared else owner.values
        target.setdefault(name, []).append(value)

    def bind_all(self, scope: int, names: Iterable[str]) -> None:
        for name in names:
            self.bind(scope, name)

    def bind_import(self, scope: int, name: str, source: ImportSource) -> None:
        if name == STAR:
            self._scopes[scope].stars.append(Binding(name, source=source))
        else:
            self._scopes[scope].sources.setdefault(name, []).append(source)

    def bind_outer(
        self, target: int, name: str, value: str, scope: int, declared: bool = False
    ) -> None:
        """Bind in ``target`` a value that is described by the names of ``scope``."""

        if target == scope:
            self.bind(scope, name, value, declared)
            return
        if self._names_type_parameter(value, scope):
            value = UNKNOWN
        self._scopes[target].definitions.add(name)
        self._outer_values.append((target, name, value, scope, declared))

    def reassign(self, scope: int, name: str, value: str = UNKNOWN) -> None:
        """Assign to a variable that ``scope`` or a scope around it declares."""

        self._reassigned.append((scope, name, value))

    def assign_member(
        self, scope: int, receiver: str, name: str, value: str, declared: bool = False
    ) -> None:
        """Bind ``receiver.name`` when ``receiver`` is the enclosing instance."""

        current = scope
        while self._scopes[current].kind is ScopeKind.FUNCTION:
            values = self._scopes[current].values.get(receiver)
            if values is not None:
                parent = self._scopes[current].parent
                if values[0] in (SELF, CLASS) and parent is not None:
                    self.bind_outer(parent, name, value, scope, declared)
                return
            current = self._scopes[current].parent or 0

    def define(
        self,
        scope: int,
        name: str,
        node: Node,
        body: int,
        returns: str = UNKNOWN,
        is_property: bool = False,
    ) -> None:
        """Name a function whose definition is ``node`` and body scope is ``body``."""

        if self._names_type_parameter(returns, body):
            returns = UNKNOWN
        point = node.start_point
        symbol = FunctionSymbol(name, point.row + 1, point.column, returns, is_property)
        self._scopes[scope].functions.append((symbol, body))
        self._scopes[scope].definitions.add(name)

    def add_return(self, scope: int, value: str) -> None:
        self._scopes[self.outside_blocks(scope)].returns.append((value, scope))

    def mark_generator(self, scope: int) -> None:
        self._scopes[self.outside_blocks(scope)].generator = True

    # Finishing

    def _finish(self) -> FileSymbols:
        for scope, name, value in self._reassigned:
            current: int | None = scope
            while current is not None and not self._scopes[current].binds(name):
                current = self._scopes[current].parent
            if current is None:
                continue
            if current == 0 or self.outside_blocks(current) == self.outside_blocks(scope):
                self.bind_outer(current, name, value, scope)
            else:
                self.bind(current, name)
        for target, name, value, scope, declared in self._outer_values:
            self.bind(target, name, self._inline(value, scope, target), declared)
        return FileSymbols(
            family=self.family,
            package=self.package,
            scopes=tuple(map(self._finish_scope, self._scopes)),
            exports=tuple(self.exports),
        )

    def _finish_scope(self, scope: _OpenScope) -> Scope:
        names = dict.fromkeys([*scope.sources, *scope.declared, *scope.values])
        return Scope(
            kind=scope.kind,
            parent=scope.parent,
            name=scope.name,
            bases=tuple(scope.bases),
            bindings=(
                *(binding for name in names if (binding := scope.binding(name))),
                *scope.stars,
            ),
            functions=tuple(
                self._with_inferred_return(symbol, body) for symbol, body in scope.functions
            ),
        )

    def _with_inferred_return(self, symbol: FunctionSymbol, body: int) -> FunctionSymbol:
        """Describe the returned values when no type is declared."""

        scope = self._scopes[body]
        if symbol.returns != UNKNOWN or scope.generator:
            return symbol
        returned = _either({self._inline(value, inner) for value, inner in scope.returns})
        return replace(symbol, returns=returned)

    def _inline(self, value: str, scope: int, target: int = 0) -> str:
        """Rewrite ``value`` without the locals of the functions inside ``target``."""

        if EITHER in value:
            return _either({self._inline(item, scope, target) for item in value.split(EITHER)})
        for _ in range(MAX_INLINED_LOCALS):
            root = _ROOT.match(value)
            if root is None:
                return value
            current = scope
            while current != target and self._scopes[current].kind is ScopeKind.FUNCTION:
                if self._scopes[current].binds(root[0]):
                    break
                current = self._scopes[current].parent or 0
            else:
                return value
            binding = self._scopes[current].binding(root[0])
            if binding is None or binding.value == UNKNOWN or EITHER in binding.value:
                return UNKNOWN
            value = binding.value + value[root.end() :]
            scope = current
        return UNKNOWN


def _roots(value: str) -> set[str]:
    return {root[0] for item in value.split(EITHER) if (root := _ROOT.match(item))}


def linked(value: str, link: str) -> str:
    """Append ``link`` to every alternative of an expression."""

    return EITHER.join(item + link for item in value.split(EITHER))


def _either(values: set[str]) -> str:
    """Combine the values one name was given."""

    known = sorted({item for value in values for item in value.split(EITHER)} - {NO_VALUE})
    if not known or len(known) > MAX_ALTERNATIVES or any(v.startswith(UNKNOWN) for v in known):
        return UNKNOWN
    return EITHER.join(known)


def text(node: Node | None) -> str:
    """Return the source of ``node``."""

    return "" if node is None or node.text is None else node.text.decode("utf-8", "replace")


def children_of_type(node: Node | None, *types: str) -> Iterator[Node]:
    if node is not None:
        yield from (child for child in node.children if child.type in types)
