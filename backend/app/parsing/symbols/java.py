"""Names bound by a Java file."""

from collections.abc import Iterator

from tree_sitter import Node

from app.parsing.symbols.builder import NO_VALUE, SymbolReader, children_of_type, text
from app.parsing.symbols.records import (
    CLASS,
    SELF,
    STAR,
    SUPER,
    UNKNOWN,
    ImportSource,
    ScopeKind,
)


_COLLECTION_TYPES = frozenset({"ArrayList", "Collection", "Iterable", "LinkedList", "List", "Set"})
_TYPE_NODES = (
    "type_identifier",
    "scoped_type_identifier",
    "generic_type",
    "array_type",
    "integral_type",
    "floating_point_type",
    "boolean_type",
)


class JavaSymbolReader(SymbolReader):
    """Java scopes: members of enclosing classes are visible by their bare names."""

    family = "java"

    def expression_step(self, node: Node) -> str | tuple[Node | None, str]:
        match node.type:
            case "identifier":
                return text(node)
            case "null_literal":
                return NO_VALUE
            case "this":
                return SELF
            case "super":
                return SUPER
            case "field_access":
                field = node.child_by_field_name("field")
                owner = node.child_by_field_name("object")
                if field is not None and field.type == "this":  # Outer.this
                    return owner, "{}"
                return owner, f".{text(field)}"
            case "method_invocation":
                owner = node.child_by_field_name("object")
                name = text(node.child_by_field_name("name"))
                return f"{name}()" if owner is None else (owner, f".{name}()")
            case "object_creation_expression" | "cast_expression":
                return self._type(node.child_by_field_name("type"))
            case "parenthesized_expression":
                return (node.named_children[0] if node.named_children else None), ""
            case "array_access":
                return node.child_by_field_name("array"), "[i]"
        return UNKNOWN

    def _type(self, node: Node | None) -> str:
        """Describe an instance of a type."""

        if node is None:
            return UNKNOWN
        match node.type:
            case "type_identifier" | "scoped_type_identifier":
                return f"{text(node)}{{}}"
            case "array_type":
                return f"{self._type(node.child_by_field_name('element'))}[]"
            case "generic_type" if node.named_children:
                name = text(node.named_children[0])
                if name in _COLLECTION_TYPES:
                    arguments = next(children_of_type(node, "type_arguments"), None)
                    argument = next(children_of_type(arguments, *_TYPE_NODES), None)
                    return f"{self._type(argument)}[]"
                return f"{name}{{}}"
        return UNKNOWN

    def _visit_type_declaration(self, node: Node, scope: int) -> int:
        bases = [
            self._type(base).removesuffix("{}") for base in self._declared_bases(node)
        ]
        inner = self.open_scope(
            ScopeKind.CLASS, scope, text(node.child_by_field_name("name")), bases
        )
        self.add_type_parameters(inner, node.child_by_field_name("type_parameters"))
        self._bind_parameters(node, inner)  # record components
        return inner

    @staticmethod
    def _declared_bases(node: Node) -> Iterator[Node]:
        for clause in children_of_type(
            node, "superclass", "super_interfaces", "extends_interfaces"
        ):
            yield from children_of_type(clause, *_TYPE_NODES)
            for types in children_of_type(clause, "type_list"):
                yield from children_of_type(types, *_TYPE_NODES)

    def _visit_class_body(self, node: Node, scope: int) -> int | None:
        """Open the body of an anonymous class or of an enum constant."""

        owner = node.parent
        if owner is not None and owner.type == "object_creation_expression":
            base = self._type(owner.child_by_field_name("type")).removesuffix("{}")
            return self.open_scope(ScopeKind.CLASS, scope, bases=[base])
        if owner is not None and owner.type == "enum_constant":
            return self.open_scope(ScopeKind.CLASS, scope, bases=[CLASS])
        return None

    def _bind_parameters(self, node: Node, scope: int) -> None:
        parameters = node.child_by_field_name("parameters")
        if parameters is None:
            return
        if parameters.type == "identifier":
            self.bind(scope, text(parameters))
        self.bind_all(scope, map(text, children_of_type(parameters, "identifier")))
        for parameter in children_of_type(parameters, "formal_parameter"):
            self._bind_typed(parameter, scope)
        for parameter in children_of_type(parameters, "spread_parameter"):
            described = f"{self._type(next(children_of_type(parameter, *_TYPE_NODES), None))}[]"
            for declarator in children_of_type(parameter, "variable_declarator"):
                name = text(declarator.child_by_field_name("name"))
                self.bind(scope, name, described, declared=True)

    def _bind_typed(self, node: Node, scope: int, value: str = UNKNOWN) -> None:
        """Bind the ``name`` of ``node`` to its declared type, or for ``var`` to ``value``."""

        name = text(node.child_by_field_name("name"))
        annotation = node.child_by_field_name("type")
        if text(annotation) != "var":
            value = self._type(annotation)
        self.bind(scope, name, value, declared=True)

    def _visit_method(self, node: Node, scope: int) -> int:
        body = self.open_scope(ScopeKind.FUNCTION, scope)
        self.add_type_parameters(body, node.child_by_field_name("type_parameters"))
        self._bind_parameters(node, body)
        if node.type == "method_declaration":
            name = text(node.child_by_field_name("name"))
            self.define(scope, name, node, body, self._type(node.child_by_field_name("type")))
        return body

    def _visit_lambda(self, node: Node, scope: int) -> int:
        body = self.open_scope(ScopeKind.FUNCTION, scope)
        self._bind_parameters(node, body)
        return body

    def _visit_variables(self, node: Node, scope: int) -> None:
        annotation = node.child_by_field_name("type")
        for declarator in children_of_type(node, "variable_declarator"):
            if text(annotation) == "var":
                described = self.expression(declarator.child_by_field_name("value"))
            else:
                described = self._type(annotation)
            name = text(declarator.child_by_field_name("name"))
            self.bind(scope, name, described, declared=True)

    def _visit_for_each(self, node: Node, scope: int) -> None:
        element = f"{self.expression(node.child_by_field_name('value'))}[i]"
        self._bind_typed(node, scope, element)

    def _visit_resource(self, node: Node, scope: int) -> None:
        if node.child_by_field_name("name") is not None:
            self._bind_typed(node, scope, self.expression(node.child_by_field_name("value")))

    def _visit_catch_parameter(self, node: Node, scope: int) -> None:
        self.bind(scope, text(node.child_by_field_name("name")))

    def _visit_instanceof(self, node: Node, scope: int) -> None:
        name = node.child_by_field_name("name")
        if name is not None:
            described = self._type(node.child_by_field_name("right"))
            self.bind(scope, text(name), described, declared=True)

    def _visit_package(self, node: Node, scope: int) -> None:
        self.package = text(
            next(children_of_type(node, "scoped_identifier", "identifier"), None)
        )

    def _visit_import(self, node: Node, scope: int) -> None:
        name = text(next(children_of_type(node, "scoped_identifier", "identifier"), None))
        if any(children_of_type(node, "asterisk")):
            self.bind_import(scope, STAR, ImportSource(name, STAR))
        else:
            module, _, member = name.rpartition(".")
            self.bind_import(scope, member, ImportSource(module, member))

    visitors = {
        "class_declaration": _visit_type_declaration,
        "interface_declaration": _visit_type_declaration,
        "enum_declaration": _visit_type_declaration,
        "record_declaration": _visit_type_declaration,
        "class_body": _visit_class_body,
        "method_declaration": _visit_method,
        "constructor_declaration": _visit_method,
        "compact_constructor_declaration": _visit_method,
        "lambda_expression": _visit_lambda,
        "field_declaration": _visit_variables,
        "constant_declaration": _visit_variables,
        "local_variable_declaration": _visit_variables,
        "enhanced_for_statement": _visit_for_each,
        "resource": _visit_resource,
        "catch_formal_parameter": _visit_catch_parameter,
        "instanceof_expression": _visit_instanceof,
        "package_declaration": _visit_package,
        "import_declaration": _visit_import,
    }
