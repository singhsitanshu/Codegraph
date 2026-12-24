"""Names bound by a JavaScript or TypeScript file."""

from collections.abc import Iterator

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
    DEFAULT_EXPORT,
    MODULE_EXPORTS,
    SELF,
    STAR,
    SUPER,
    UNKNOWN,
    Binding,
    ImportSource,
    ScopeKind,
)


_WRAPPER_TYPES = frozenset({"Awaited", "NonNullable", "Promise", "PromiseLike", "Readonly"})
_COLLECTION_TYPES = frozenset(
    {"Array", "AsyncIterable", "Iterable", "ReadonlyArray", "ReadonlySet", "Set"}
)
# Syntax that leaves the value it wraps unchanged; the value is the first child.
_TRANSPARENT_NODES = frozenset(
    {
        "as_expression",
        "await_expression",
        "non_null_expression",
        "parenthesized_expression",
        "satisfies_expression",
    }
)
_FUNCTION_VALUES = frozenset({"arrow_function", "function_expression", "generator_function"})
_CLASSES = frozenset({"abstract_class_declaration", "class", "class_declaration"})
# A block below any other node is the body of a function or namespace.
_BLOCK_PARENTS = frozenset(
    {
        "catch_clause",
        "do_statement",
        "else_clause",
        "finally_clause",
        "for_in_statement",
        "for_statement",
        "if_statement",
        "labeled_statement",
        "program",
        "statement_block",
        "switch_case",
        "switch_default",
        "try_statement",
        "while_statement",
    }
)
_MEMBER_VALUES = _FUNCTION_VALUES | {
    "call_expression",
    "identifier",
    "member_expression",
    "new_expression",
}


def _string(node: Node | None) -> str:
    return "".join(map(text, children_of_type(node, "string_fragment")))


def _has_token(node: Node, token: str) -> bool:
    return any(child.type == token for child in node.children)


def _first(node: Node | None) -> Node | None:
    return node.named_children[0] if node is not None and node.named_children else None


def _unwrap(node: Node | None) -> Node | None:
    while node is not None and node.type in _TRANSPARENT_NODES:
        node = _first(node)
    return node


def _outermost(node: Node) -> Node:
    """Return the widest expression that has the same value as ``node``."""

    while node.parent is not None and node.parent.type in _TRANSPARENT_NODES:
        node = node.parent
    return node


def _imported_module(node: Node | None) -> str:
    """Return the specifier of ``require("x")`` or ``await import("x")``."""

    node = _unwrap(node)
    if node is None or node.type != "call_expression":
        return ""
    if text(node.child_by_field_name("function")) not in ("require", "import"):
        return ""
    return _string(_first(node.child_by_field_name("arguments")))


def _pattern_names(pattern: Node | None) -> Iterator[str]:
    """Yield the names a pattern binds, but not its keys or default values."""

    stack = [pattern]
    while stack:
        node = stack.pop()
        if node is None:
            continue
        if node.type in ("identifier", "shorthand_property_identifier_pattern"):
            yield text(node)
        elif node.type in ("assignment_pattern", "object_assignment_pattern"):
            stack.append(node.child_by_field_name("left"))
        elif node.type == "pair_pattern":
            stack.append(node.child_by_field_name("value"))
        elif node.type.endswith("_pattern"):
            stack.extend(node.named_children)


class JavaScriptSymbolReader(SymbolReader):
    """JavaScript scopes: members are only reachable through ``this`` or their owner."""

    family = "javascript"

    def expression_step(self, node: Node) -> str | tuple[Node | None, str]:
        match node.type:
            case "identifier" | "this" | "shorthand_property_identifier":
                return text(node)
            case "null" | "undefined":
                return NO_VALUE
            case "super":
                return SUPER
            case "member_expression":
                name = text(node.child_by_field_name("property"))
                return node.child_by_field_name("object"), f".{name}"
            case "call_expression":
                function = node.child_by_field_name("function")
                if function is not None and function.type == "member_expression":
                    if text(function.child_by_field_name("property")) == "bind":
                        return function.child_by_field_name("object"), ""
                return function, "()"
            case "new_expression":
                return node.child_by_field_name("constructor"), "{}"
            case "subscript_expression":
                return node.child_by_field_name("object"), "[i]"
            case "as_expression" if node.named_child_count > 1:
                described = self._type(node.named_children[1])
                return (_first(node), "") if described == UNKNOWN else described
            case kind if kind in _TRANSPARENT_NODES:
                return _first(node), ""
        return UNKNOWN

    def alternatives(self, node: Node) -> list[Node | None]:
        match node.type:
            case "parenthesized_expression":
                return node.named_children[:1]
            case "binary_expression" if _has_token(node, "||") or _has_token(node, "??"):
                return [node.child_by_field_name("left"), node.child_by_field_name("right")]
            case "ternary_expression":
                fields = ("consequence", "alternative")
                return [node.child_by_field_name(field) for field in fields]
        return []

    def _type(self, node: Node | None) -> str:
        """Describe an instance of the type an annotation names."""

        if node is None:
            return UNKNOWN
        match node.type:
            case "type_identifier" | "nested_type_identifier":
                return f"{text(node)}{{}}"
            case "this_type":
                return SELF
            case "array_type":
                return f"{self._type(_first(node))}[]"
            case "type_annotation" | "parenthesized_type" | "readonly_type":
                return self._type(_first(node))
            case "literal_type" if text(node) in ("null", "undefined"):
                return NO_VALUE
            case "predefined_type" if text(node) in ("undefined", "void"):
                return NO_VALUE
            case "union_type":
                types = {self._type(child) for child in node.named_children} - {NO_VALUE}
                return types.pop() if len(types) == 1 else UNKNOWN
            case "generic_type":
                name = text(node.child_by_field_name("name"))
                argument = _first(node.child_by_field_name("type_arguments"))
                if name in _WRAPPER_TYPES:
                    return self._type(argument)
                if name in _COLLECTION_TYPES:
                    return f"{self._type(argument)}[]"
                return f"{name}{{}}"
        return UNKNOWN

    # Functions

    def _open_function(self, node: Node, scope: int, this: str | None) -> int:
        """Open a function body; ``this`` is ``None`` when it is the outer one."""

        body = self.open_scope(ScopeKind.FUNCTION, scope)
        self.add_type_parameters(body, node.child_by_field_name("type_parameters"))
        if this is not None:
            self.bind(body, "this", this)
        parameters = node.child_by_field_name("parameters")
        for parameter in parameters.named_children if parameters is not None else ():
            pattern = parameter.child_by_field_name("pattern") or parameter
            annotation = parameter.child_by_field_name("type")
            if pattern.type == "identifier" and annotation is not None:
                name, described = text(pattern), self._type(annotation)
                self.bind(body, name, described, declared=True)
                if self.is_class(scope) and (
                    _has_token(parameter, "accessibility_modifier")
                    or _has_token(parameter, "readonly")
                ):
                    self.bind(scope, name, described, declared=True)
            elif pattern.type != "this":
                self.bind_all(body, _pattern_names(pattern))
        single = node.child_by_field_name("parameter")
        if single is not None:
            self.bind(body, text(single))
        result = node.child_by_field_name("body")
        if result is not None and result.type != "statement_block":
            self.add_return(body, self.expression(result))
        return body

    def _visit_function_declaration(self, node: Node, scope: int) -> int:
        body = self._open_function(node, scope, UNKNOWN)
        name = text(node.child_by_field_name("name"))
        returns = self._type(node.child_by_field_name("return_type")) or UNKNOWN
        self.define(self.outside_blocks(scope), name, node, body, returns)
        if node.type.startswith("generator"):
            self.mark_generator(body)
        return body

    def _visit_function_value(self, node: Node, scope: int) -> int:
        arrow = node.type == "arrow_function"
        body = self._open_function(node, scope, None if arrow else UNKNOWN)
        own_name = node.child_by_field_name("name")
        if own_name is not None:
            self.bind(body, text(own_name))
        declarator = node.parent
        if (
            declarator is not None
            and declarator.type == "variable_declarator"
            and node.type != "generator_function"
        ):
            name = declarator.child_by_field_name("name")
            if name is not None and name.type == "identifier":
                returns = self._type(node.child_by_field_name("return_type")) or UNKNOWN
                declaring = self._declaring(declarator, scope)
                self.define(declaring, text(name), declarator, body, returns)
        return body

    def _visit_method(self, node: Node, scope: int) -> int:
        body = self._open_function(node, scope, CLASS if _has_token(node, "static") else SELF)
        name = node.child_by_field_name("name")
        if name is not None and name.type == "property_identifier" and not _has_token(node, "set"):
            returns = self._type(node.child_by_field_name("return_type")) or UNKNOWN
            self.define(
                scope, text(name), node, body, returns, is_property=_has_token(node, "get")
            )
        if _has_token(node, "*"):
            self.mark_generator(body)
        return body

    # Classes and object literals

    def _value_name(self, node: Node, scope: int) -> str:
        """Return the name that a class or object literal is stored under."""

        value = _outermost(node)
        parent = value.parent
        if parent is None:
            return ""
        if parent.type == "variable_declarator":
            name = parent.child_by_field_name("name")
            return text(name) if name is not None and name.type == "identifier" else ""
        if parent.type == "export_statement" and _has_token(parent, "default"):
            return DEFAULT_EXPORT
        if parent.type == "assignment_expression":
            left = text(parent.child_by_field_name("left"))
            is_export = left == "module.exports" and self.outside_blocks(scope) == 0
            return DEFAULT_EXPORT if is_export else ""
        if parent.type == "pair" and self.is_class(scope):
            return text(parent.child_by_field_name("key"))
        return ""

    def _visit_class(self, node: Node, scope: int) -> int:
        name = text(node.child_by_field_name("name")) or self._value_name(node, scope)
        bases = []
        for heritage in children_of_type(node, "class_heritage"):
            extends = next(children_of_type(heritage, "extends_clause"), None)
            if extends is not None:
                bases.append(self.expression(extends.child_by_field_name("value")))
            elif not any(children_of_type(heritage, "implements_clause")):
                bases.append(self.expression(_first(heritage)))
        return self._open_class(node, scope, name, bases)

    def _open_class(self, node: Node, scope: int, name: str, bases: list[str]) -> int:
        if name == DEFAULT_EXPORT:
            scope = self.outside_blocks(scope)
        inner = self.open_scope(ScopeKind.CLASS, scope, name, bases)
        self.add_type_parameters(inner, node.child_by_field_name("type_parameters"))
        return inner

    def _visit_interface(self, node: Node, scope: int) -> int:
        bases = [
            self._type(base).removesuffix("{}")
            for clause in children_of_type(node, "extends_type_clause")
            for base in clause.named_children
        ]
        return self._open_class(node, scope, text(node.child_by_field_name("name")), bases)

    def _visit_object(self, node: Node, scope: int) -> int | None:
        members = node.named_children
        if (
            node.parent is not None
            and node.parent.type == "pair"
            and not any(
                child.type != "pair"
                or getattr(child.child_by_field_name("value"), "type", "")
                in _MEMBER_VALUES | {"object"}
                for child in members
            )
        ):
            return None  # plain data has no members that could be called
        spreads = [
            self.expression(_first(child)) for child in children_of_type(node, "spread_element")
        ]
        name = self._value_name(node, scope)
        inner = self._open_class(node, scope, name, spreads)
        for child in members:
            if child.type == "shorthand_property_identifier":
                self.bind(inner, text(child), text(child))
            elif child.type == "pair":
                value = _unwrap(child.child_by_field_name("value"))
                if value is None or value.type == "object" or value.type in _CLASSES:
                    continue
                described = self.expression(child.child_by_field_name("value"))
                if described != UNKNOWN or spreads:
                    self.bind(inner, text(child.child_by_field_name("key")), described)
        return inner

    def _visit_field(self, node: Node, scope: int) -> None:
        name = node.child_by_field_name("name") or node.child_by_field_name("property")
        annotation = node.child_by_field_name("type")
        if annotation is not None:
            self.bind(scope, text(name), self._type(annotation), declared=True)
        else:
            value = node.child_by_field_name("value")
            described = NO_VALUE if value is None else self.expression(value)
            if described.startswith("this"):
                described = SELF + described.removeprefix("this")
            self.bind(scope, text(name), described)

    def _visit_enum(self, node: Node, scope: int) -> None:
        self.bind(scope, text(node.child_by_field_name("name")))

    def _visit_namespace(self, node: Node, scope: int) -> int:
        name = text(node.child_by_field_name("name"))
        return self.open_scope(ScopeKind.NAMESPACE, scope, name)

    # Variables

    def _visit_block(self, node: Node, scope: int) -> int | None:
        if node.type == "statement_block" and (
            node.parent is None or node.parent.type not in _BLOCK_PARENTS
        ):
            return None
        return self.open_block(scope)

    def _declaring(self, declarator: Node, scope: int) -> int:
        """Return the scope that a declaration binds in: ``var`` ignores blocks."""

        declaration = declarator.parent
        is_var = declaration is not None and declaration.type == "variable_declaration"
        return self.outside_blocks(scope) if is_var else scope

    def _visit_declarator(self, node: Node, scope: int) -> None:
        target = node.child_by_field_name("name")
        value = node.child_by_field_name("value")
        if target is None:
            return
        annotation = node.child_by_field_name("type")
        declaring = self._declaring(node, scope)
        if target.type == "identifier":
            inner = _unwrap(value)
            module, member = _imported_module(value), None
            if inner is not None and inner.type == "member_expression":  # require("x").y
                module = _imported_module(inner.child_by_field_name("object"))
                member = text(inner.child_by_field_name("property"))
            if value is not None and value.type in ("arrow_function", "function_expression"):
                return
            if inner is not None and (inner.type == "object" or inner.type in _CLASSES):
                return
            if module:
                self.bind_import(declaring, text(target), ImportSource(module, member))
            elif annotation is not None:
                self.bind(declaring, text(target), self._type(annotation), declared=True)
            else:
                described = NO_VALUE if value is None else self.expression(value)
                self.bind_outer(declaring, text(target), described, scope)
        elif target.type == "object_pattern":
            self._bind_object_pattern(target, value, declaring, scope)
        else:
            self.bind_all(declaring, _pattern_names(target))

    def _bind_object_pattern(
        self, pattern: Node, value: Node | None, declaring: int, scope: int
    ) -> None:
        module = _imported_module(value)
        owner = self.expression(value)
        for item in pattern.named_children:
            if item.type == "shorthand_property_identifier_pattern":
                key = local = text(item)
            elif item.type == "pair_pattern" and (
                getattr(item.child_by_field_name("value"), "type", "") == "identifier"
            ):
                key = text(item.child_by_field_name("key"))
                local = text(item.child_by_field_name("value"))
            else:
                self.bind_all(declaring, _pattern_names(item))
                continue
            if module:
                self.bind_import(declaring, local, ImportSource(module, key))
            else:
                self.bind_outer(declaring, local, linked(owner, f".{key}"), scope)

    def _visit_for_in(self, node: Node, scope: int) -> int:
        target = node.child_by_field_name("left")
        element = UNKNOWN
        if _has_token(node, "of"):
            element = linked(self.expression(node.child_by_field_name("right")), "[i]")
        kind = text(node.child_by_field_name("kind"))
        body = self.open_block(scope)
        declaring = self.outside_blocks(scope) if kind == "var" else body
        if target is not None and target.type == "identifier" and kind:
            self.bind_outer(declaring, text(target), element, body)
        elif kind:
            self.bind_all(declaring, _pattern_names(target))
        else:
            for name in _pattern_names(target):
                self.reassign(scope, name)
        return body

    def _visit_catch(self, node: Node, scope: int) -> int:
        body = self.open_block(scope)
        self.bind_all(body, _pattern_names(node.child_by_field_name("parameter")))
        return body

    def _visit_assignment(self, node: Node, scope: int) -> None:
        left = node.child_by_field_name("left")
        right = node.child_by_field_name("right")
        if left is None:
            return
        if left.type != "member_expression":
            described = self.expression(right) if left.type == "identifier" else UNKNOWN
            for name in _pattern_names(left):
                self.reassign(scope, name, described)
            return
        owner = text(left.child_by_field_name("object"))
        name = text(left.child_by_field_name("property"))
        if owner == "this":
            described = self.expression(right)
            if described != f"this.{name}":  # this.run = this.run.bind(this)
                self.assign_member(scope, owner, name, described)
        elif self.outside_blocks(scope) != 0:
            return
        elif f"{owner}.{name}" == "module.exports":
            inner = _unwrap(right)
            named = inner is not None and (inner.type == "object" or inner.type in _CLASSES)
            described = DEFAULT_EXPORT if named else self.expression(right)
            self.exports.append(Binding(MODULE_EXPORTS, described))
        elif owner in ("exports", "module.exports"):
            self.exports.append(Binding(name, self.expression(right)))

    # Modules

    def _visit_import(self, node: Node, scope: int) -> None:
        for clause in children_of_type(node, "import_require_clause"):
            module = _string(clause.child_by_field_name("source"))
            for name in children_of_type(clause, "identifier"):
                self.bind_import(scope, text(name), ImportSource(module))
        module = _string(node.child_by_field_name("source"))
        for clause in children_of_type(node, "import_clause"):
            for item in clause.named_children:
                if item.type == "identifier":
                    self.bind_import(scope, text(item), ImportSource(module, DEFAULT_EXPORT))
                elif item.type == "namespace_import":
                    self.bind_import(scope, text(_first(item)), ImportSource(module))
                for specifier in children_of_type(item, "import_specifier"):
                    name = specifier.child_by_field_name("name")
                    alias = specifier.child_by_field_name("alias") or name
                    self.bind_import(scope, text(alias), ImportSource(module, text(name)))

    def _visit_export(self, node: Node, scope: int) -> None:
        if scope != 0:
            return
        module = _string(node.child_by_field_name("source"))
        for clause in children_of_type(node, "export_clause"):
            for specifier in children_of_type(clause, "export_specifier"):
                name = text(specifier.child_by_field_name("name"))
                alias = text(specifier.child_by_field_name("alias")) or name
                source = ImportSource(module, name) if module else None
                self.exports.append(Binding(alias, name, source))
        for namespace in children_of_type(node, "namespace_export"):
            self.exports.append(Binding(text(_first(namespace)), source=ImportSource(module)))
        if module and _has_token(node, STAR):
            self.exports.append(Binding(STAR, source=ImportSource(module, STAR)))
        declaration = node.child_by_field_name("declaration")
        if not _has_token(node, "default"):
            self._export_declared(declaration)
            return
        value = _unwrap(node.child_by_field_name("value"))
        name = text(declaration.child_by_field_name("name")) if declaration is not None else ""
        if not name:
            named = value is None or value.type == "object" or value.type in _CLASSES
            name = DEFAULT_EXPORT if named else self.expression(value)
        self.exports.append(Binding(DEFAULT_EXPORT, name))

    def _export_declared(self, declaration: Node | None) -> None:
        """Record what ``export const``, ``export class`` and the like offer."""

        if declaration is not None and declaration.type == "ambient_declaration":
            declaration = _first(declaration)
        if declaration is None:
            return
        names = [text(declaration.child_by_field_name("name"))]
        for declarator in children_of_type(declaration, "variable_declarator"):
            names.extend(_pattern_names(declarator.child_by_field_name("name")))
        self.exports.extend(Binding(name, name) for name in names if name)

    def _visit_return(self, node: Node, scope: int) -> None:
        if node.named_children:
            self.add_return(scope, self.expression(node.named_children[0]))

    def _visit_yield(self, node: Node, scope: int) -> None:
        self.mark_generator(scope)

    visitors = {
        "function_declaration": _visit_function_declaration,
        "generator_function_declaration": _visit_function_declaration,
        "arrow_function": _visit_function_value,
        "function_expression": _visit_function_value,
        "generator_function": _visit_function_value,
        "method_definition": _visit_method,
        "class_declaration": _visit_class,
        "abstract_class_declaration": _visit_class,
        "class": _visit_class,
        "interface_declaration": _visit_interface,
        "object": _visit_object,
        "field_definition": _visit_field,
        "public_field_definition": _visit_field,
        "property_signature": _visit_field,
        "enum_declaration": _visit_enum,
        "internal_module": _visit_namespace,
        "variable_declarator": _visit_declarator,
        "statement_block": _visit_block,
        "switch_body": _visit_block,
        "for_statement": _visit_block,
        "for_in_statement": _visit_for_in,
        "catch_clause": _visit_catch,
        "assignment_expression": _visit_assignment,
        "import_statement": _visit_import,
        "export_statement": _visit_export,
        "return_statement": _visit_return,
        "yield_expression": _visit_yield,
    }
