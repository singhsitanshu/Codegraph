"""Names bound by a Python file."""

import ast

from tree_sitter import Node

from app.parsing.symbols.builder import (
    NO_VALUE,
    SymbolReader,
    children_of_type,
    linked,
    text,
)
from app.parsing.symbols.records import (
    CLASS,
    SELF,
    STAR,
    SUPER,
    UNKNOWN,
    Binding,
    ImportSource,
    ScopeKind,
)


# Annotations that stand for the type they wrap, by the position of that type.
_WRAPPER_TYPES = {
    "Annotated": 0,
    "Awaitable": 0,
    "ClassVar": 0,
    "Coroutine": 2,
    "Final": 0,
    "Optional": 0,
    "Required": 0,
    "NotRequired": 0,
}
_COLLECTION_TYPES = frozenset(
    {
        "AsyncGenerator",
        "AsyncIterable",
        "AsyncIterator",
        "Collection",
        "Generator",
        "Iterable",
        "Iterator",
        "List",
        "Sequence",
        "Set",
        "deque",
        "frozenset",
        "list",
        "set",
    }
)
# Bases that add no methods a repository class could be confused with.
_MARKER_BASES = frozenset({"ABC", "Generic", "Protocol", "object"})
_CLASS_RECEIVER_METHODS = frozenset({"__new__", "__init_subclass__", "__class_getitem__"})
_PROPERTY_DECORATORS = frozenset({"property", "cached_property"})
_CONTEXT_MANAGER_DECORATORS = frozenset({"contextmanager", "asynccontextmanager"})
# These definitions share a name with the implementation but are never called.
_IGNORED_DECORATORS = frozenset({"overload", "setter", "deleter"})


def _dotted(node: ast.expr) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        owner = _dotted(node.value)
        return owner and f"{owner}.{node.attr}"
    return ""


def _annotated_type(node: ast.expr) -> str:
    if isinstance(node, ast.Constant):
        if node.value is None:
            return NO_VALUE
        return _annotation(node.value) if isinstance(node.value, str) else UNKNOWN
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.BitOr):
        return _union([node.left, node.right])
    if isinstance(node, ast.Subscript):
        name = _dotted(node.value).rpartition(".")[2]
        arguments = node.slice.elts if isinstance(node.slice, ast.Tuple) else [node.slice]
        if name in _WRAPPER_TYPES:
            position = _WRAPPER_TYPES[name]
            return _annotated_type(arguments[position]) if position < len(arguments) else UNKNOWN
        if name in _COLLECTION_TYPES or (
            name in ("tuple", "Tuple") and len(arguments) == 2 and _is_ellipsis(arguments[1])
        ):
            return f"{_annotated_type(arguments[0]) or UNKNOWN}[]"
        if name == "Union":
            return _union(arguments)
        if name in ("type", "Type"):
            return _annotated_type(arguments[0]).removesuffix("{}") or UNKNOWN
        node = node.value
    name = _dotted(node)
    if name.rpartition(".")[2] == "Self":
        return SELF
    return f"{name}{{}}" if name else UNKNOWN


def _is_ellipsis(node: ast.expr) -> bool:
    return isinstance(node, ast.Constant) and node.value is Ellipsis


def _union(members: list[ast.expr]) -> str:
    types = {_annotated_type(member) for member in members} - {NO_VALUE}
    return types.pop() if len(types) == 1 else UNKNOWN


def _annotation(source: str) -> str:
    """Describe an instance of the type an annotation names."""

    try:
        return _annotated_type(ast.parse(source.strip(), mode="eval").body)
    except (SyntaxError, ValueError, RecursionError, MemoryError):
        return UNKNOWN


class PythonSymbolReader(SymbolReader):
    """Python scopes: class bodies are not visible from the methods inside them."""

    family = "python"

    def __init__(self, root: Node, call_node_types: frozenset[str]) -> None:
        self._globals: dict[int, set[str]] = {}
        self._nonlocals: dict[int, set[str]] = {}
        super().__init__(root, call_node_types)

    def expression_step(self, node: Node) -> str | tuple[Node | None, str]:
        match node.type:
            case "identifier":
                return text(node)
            case "none":
                return NO_VALUE
            case "attribute":
                name = text(node.child_by_field_name("attribute"))
                return node.child_by_field_name("object"), f".{name}"
            case "call":
                function = node.child_by_field_name("function")
                arguments = node.child_by_field_name("arguments")
                match text(function):
                    case "super" if arguments is not None and arguments.named_children:
                        return arguments.named_children[0], "<super>"
                    case "super":
                        return SUPER
                    case "asyncio.run" if arguments is not None and arguments.named_children:
                        return arguments.named_children[0], ""
                return function, "()"
            case "subscript":
                index = node.child_by_field_name("subscript")
                is_slice = index is not None and index.type == "slice"
                return node.child_by_field_name("value"), "[i][]" if is_slice else "[i]"
            case "await" | "parenthesized_expression":
                return (node.named_children[0] if node.named_children else None), ""
            case "assignment":  # x = y = value
                return node.child_by_field_name("right"), ""
            case "named_expression":
                return node.child_by_field_name("value"), ""
        return UNKNOWN

    def alternatives(self, node: Node) -> list[Node | None]:
        match node.type:
            case "parenthesized_expression":
                return node.named_children[:1]
            case "boolean_operator" if text(node.child_by_field_name("operator")) == "or":
                return [node.child_by_field_name("left"), node.child_by_field_name("right")]
            case "conditional_expression":
                return node.named_children[::2]
        return []

    def _in_body(self, scope: int, value: str) -> str:
        """Drop a value of a class body that starts at a name bound in that body.

        The value would later be looked up around the class, where the same name
        means something else.
        """

        return UNKNOWN if self.is_class(scope) and self.uses_name_of(scope, value) else value

    def _bind(self, scope: int, name: str, value: str = UNKNOWN, declared: bool = False) -> None:
        if name in self._globals.get(scope, ()):
            self.bind_outer(0, name, value, scope, declared)
        elif name in self._nonlocals.get(scope, ()):
            self.reassign(scope, name)
        else:
            self.bind(scope, name, self._in_body(scope, value), declared)

    def _bind_target(self, target: Node | None, scope: int, value: str = UNKNOWN) -> None:
        """Bind what an assignment target names; unpacked values are unknown."""

        stack = [(target, value)]
        while stack:
            node, value = stack.pop()
            if node is None:
                continue
            if node.type == "identifier":
                self._bind(scope, text(node), value)
            elif node.type == "attribute":
                receiver = node.child_by_field_name("object")
                if receiver is not None and receiver.type == "identifier":
                    attribute = text(node.child_by_field_name("attribute"))
                    self.assign_member(scope, text(receiver), attribute, value)
            elif node.type in _UNPACKING_NODES:
                stack.extend((child, UNKNOWN) for child in node.named_children)

    def _visit_function(self, node: Node, scope: int) -> int:
        decorators = {
            text(decorator).lstrip("@").partition("(")[0].strip().rpartition(".")[2]
            for decorator in (
                children_of_type(node.parent, "decorator")
                if node.parent is not None and node.parent.type == "decorated_definition"
                else ()
            )
        }
        name = text(node.child_by_field_name("name"))
        receiver = None
        if self.is_class(scope) and "staticmethod" not in decorators:
            by_class = "classmethod" in decorators or name in _CLASS_RECEIVER_METHODS
            receiver = CLASS if by_class else SELF
        body = self.open_scope(ScopeKind.FUNCTION, scope)
        self.add_type_parameters(body, node.child_by_field_name("type_parameters"))
        if not decorators & _IGNORED_DECORATORS:
            annotation = node.child_by_field_name("return_type")
            returns = UNKNOWN if annotation is None else _annotation(text(annotation)) or UNKNOWN
            returns = self._in_body(scope, returns)
            if receiver and annotation and text(annotation) == self._first_annotation(node):
                returns = SELF  # def method(self: T) -> T
            if decorators & _CONTEXT_MANAGER_DECORATORS:
                returns = f"{returns.removesuffix('[]')}<>" if returns.endswith("[]") else UNKNOWN
            self.define(
                scope, name, node, body, returns, is_property=bool(decorators & _PROPERTY_DECORATORS)
            )
        self._bind_parameters(node.child_by_field_name("parameters"), scope, body, receiver)
        return body

    @staticmethod
    def _first_annotation(function: Node) -> str:
        parameters = function.child_by_field_name("parameters")
        first = next(children_of_type(parameters, "typed_parameter"), None)
        if first is None or first.prev_named_sibling is not None:
            return ""
        return text(first.child_by_field_name("type"))

    def _visit_lambda(self, node: Node, scope: int) -> int:
        body = self.open_scope(ScopeKind.FUNCTION, scope)
        self._bind_parameters(node.child_by_field_name("parameters"), scope, body, None)
        return body

    def _bind_parameters(
        self, parameters: Node | None, scope: int, body: int, receiver: str | None
    ) -> None:
        if parameters is None:
            return
        for parameter in parameters.named_children:
            name = parameter.child_by_field_name("name") or parameter
            if name.type not in ("identifier", "comment"):
                name = next(children_of_type(name, *_PARAMETER_NODES), name)
            splat = name.type in ("list_splat_pattern", "dictionary_splat_pattern")
            if splat:
                name = next(children_of_type(name, "identifier"), name)
            if name.type != "identifier":
                continue
            annotation = parameter.child_by_field_name("type")
            if receiver is not None and not splat:
                self.bind(body, text(name), receiver)
            elif annotation is None or splat:
                self.bind(body, text(name))
            else:
                described = self._in_body(scope, _annotation(text(annotation)))
                self.bind(body, text(name), described, declared=True)
            receiver = None

    def _visit_class(self, node: Node, scope: int) -> int:
        bases = []
        superclasses = node.child_by_field_name("superclasses")
        for base in superclasses.named_children if superclasses is not None else ():
            if base.type in ("keyword_argument", "comment"):
                continue
            if base.type == "subscript":
                base = base.child_by_field_name("value") or base
            if text(base).rpartition(".")[2] not in _MARKER_BASES:
                bases.append(self._in_body(scope, self.expression(base)))
        name = text(node.child_by_field_name("name"))
        inner = self.open_scope(ScopeKind.CLASS, scope, name, bases)
        self.add_type_parameters(inner, node.child_by_field_name("type_parameters"))
        return inner

    def _visit_comprehension(self, node: Node, scope: int) -> int:
        return self.open_block(scope)

    def _visit_assignment(self, node: Node, scope: int) -> None:
        left = node.child_by_field_name("left")
        annotation = node.child_by_field_name("type")
        if scope == 0 and text(left) == "__all__":
            if node.parent.parent.type == "module":  # not one of several branches
                self.exports.clear()
            self._export_all(node.child_by_field_name("right"))
        if left is None or annotation is None:
            self._bind_target(left, scope, self.expression(node.child_by_field_name("right")))
            return
        value = _annotation(text(annotation))
        if left.type == "identifier":
            self._bind(scope, text(left), value, declared=True)
        elif left.type == "attribute":
            receiver = text(left.child_by_field_name("object"))
            attribute = text(left.child_by_field_name("attribute"))
            self.assign_member(scope, receiver, attribute, value, declared=True)

    def _visit_augmented_assignment(self, node: Node, scope: int) -> None:
        if scope == 0 and text(node.child_by_field_name("left")) == "__all__":
            self._export_all(node.child_by_field_name("right"))

    def _export_all(self, names: Node | None) -> None:
        """Record the names in ``__all__``, or ``*`` when they are computed.

        ``__all__`` itself is recorded too, so an empty list still counts as one.
        """

        self.exports.append(Binding("__all__"))
        items = names.named_children if names and names.type in ("list", "tuple") else [names]
        for item in items:
            if item is not None and item.type == "comment":
                continue
            content = item.named_children[1:-1] if item and item.type == "string" else []
            literal = len(content) == 1 and content[0].type == "string_content"
            self.exports.append(Binding(text(content[0]) if literal else STAR))

    def _visit_named_expression(self, node: Node, scope: int) -> None:
        name = node.child_by_field_name("name")
        value = self.expression(node.child_by_field_name("value"))
        around = self.outside_blocks(scope)  # not local to a comprehension
        if around == scope:
            self._bind_target(name, scope, value)
        else:
            self.bind_outer(around, text(name), value, scope)

    def _visit_for(self, node: Node, scope: int) -> None:
        value = linked(self.expression(node.child_by_field_name("right")), "[i]")
        self._bind_target(node.child_by_field_name("left"), scope, value)

    def _visit_as_pattern(self, node: Node, scope: int) -> None:
        target = node.child_by_field_name("alias")
        value = node.named_children[0] if node.named_children else None
        parent = node.parent.type if node.parent is not None else ""
        if parent == "with_item":
            described = linked(self.expression(value), "<as>")
        elif parent == "except_clause" and value is not None and value.type == "identifier":
            described = f"{text(value)}{{}}"
        else:
            described = UNKNOWN
        if target is None:  # case <pattern> as name
            self.bind_all(scope, map(text, children_of_type(node, "identifier")))
        else:
            self._bind_target(target.named_children[0], scope, described)

    def _visit_case_pattern(self, node: Node, scope: int) -> None:
        for child in node.named_children:
            if child.type == "keyword_pattern":
                child = child.named_children[-1]
            if child.type == "dotted_name" and child.named_child_count == 1:
                self.bind(scope, text(child))

    def _visit_splat_pattern(self, node: Node, scope: int) -> None:
        self.bind_all(scope, map(text, children_of_type(node, "identifier")))

    def _visit_global(self, node: Node, scope: int) -> None:
        outer = self._globals if node.type == "global_statement" else self._nonlocals
        names = outer.setdefault(scope, set())
        names.update(map(text, children_of_type(node, "identifier")))

    def _visit_import(self, node: Node, scope: int) -> None:
        for item in node.children_by_field_name("name"):
            if item.type == "aliased_import":
                module = text(item.child_by_field_name("name"))
                self.bind_import(
                    scope, text(item.child_by_field_name("alias")), ImportSource(module)
                )
            else:  # import a.b binds a
                package = text(item).partition(".")[0]
                self.bind_import(scope, package, ImportSource(package))

    def _visit_import_from(self, node: Node, scope: int) -> None:
        origin = node.child_by_field_name("module_name")
        if origin is None:
            return
        dotted = text(origin)
        module = dotted.lstrip(".")
        level = len(dotted) - len(module)
        module = module.strip()
        for item in node.children_by_field_name("name"):
            name = item
            if item.type == "aliased_import":
                name = item.child_by_field_name("name") or item
                item = item.child_by_field_name("alias") or item
            self.bind_import(scope, text(item), ImportSource(module, text(name), level))
        if any(children_of_type(node, "wildcard_import")):
            self.bind_import(scope, STAR, ImportSource(module, STAR, level))

    def _visit_return(self, node: Node, scope: int) -> None:
        if node.named_children:
            self.add_return(scope, self.expression(node.named_children[0]))

    def _visit_yield(self, node: Node, scope: int) -> None:
        self.mark_generator(scope)

    visitors = {
        "function_definition": _visit_function,
        "lambda": _visit_lambda,
        "class_definition": _visit_class,
        "list_comprehension": _visit_comprehension,
        "set_comprehension": _visit_comprehension,
        "dictionary_comprehension": _visit_comprehension,
        "generator_expression": _visit_comprehension,
        "assignment": _visit_assignment,
        "augmented_assignment": _visit_augmented_assignment,
        "named_expression": _visit_named_expression,
        "for_statement": _visit_for,
        "for_in_clause": _visit_for,
        "as_pattern": _visit_as_pattern,
        "case_pattern": _visit_case_pattern,
        "splat_pattern": _visit_splat_pattern,
        "global_statement": _visit_global,
        "nonlocal_statement": _visit_global,
        "import_statement": _visit_import,
        "import_from_statement": _visit_import_from,
        "return_statement": _visit_return,
        "yield": _visit_yield,
    }


_PARAMETER_NODES = ("identifier", "list_splat_pattern", "dictionary_splat_pattern")
_UNPACKING_NODES = frozenset(
    {
        "as_pattern_target",
        "expression_list",
        "list_pattern",
        "list_splat_pattern",
        "parenthesized_expression",
        "pattern_list",
        "tuple",
        "tuple_pattern",
        "list",
    }
)
