"""Names bound by a Go file."""

from collections.abc import Iterator

from tree_sitter import Node

from app.parsing.symbols.builder import NO_VALUE, SymbolReader, children_of_type, text
from app.parsing.symbols.records import STAR, UNKNOWN, ImportSource, ScopeKind


def _parameters(declaration: Node | None) -> Iterator[Node]:
    yield from children_of_type(
        declaration, "parameter_declaration", "variadic_parameter_declaration"
    )


class GoSymbolReader(SymbolReader):
    """Go scopes: package names are shared by every file of a directory."""

    family = "go"

    def expression_step(self, node: Node) -> str | tuple[Node | None, str]:
        match node.type:
            case "identifier":
                return text(node)
            case "nil":
                return NO_VALUE
            case "selector_expression":
                name = text(node.child_by_field_name("field"))
                return node.child_by_field_name("operand"), f".{name}"
            case "call_expression":
                function = node.child_by_field_name("function")
                arguments = node.child_by_field_name("arguments")
                if text(function) in ("new", "make") and arguments and arguments.named_children:
                    return self._type(arguments.named_children[0])
                return function, "()"
            case "unary_expression":
                return node.child_by_field_name("operand"), ""
            case "parenthesized_expression":
                return (node.named_children[0] if node.named_children else None), ""
            case "index_expression":
                return node.child_by_field_name("operand"), "[i]"
            case "composite_literal" | "type_assertion_expression":
                return self._type(node.child_by_field_name("type"))
        return UNKNOWN

    def _type(self, node: Node | None) -> str:
        """Describe an instance of a type; pointers are followed."""

        if node is None:
            return UNKNOWN
        match node.type:
            case "type_identifier" | "identifier" | "qualified_type" | "selector_expression":
                return f"{text(node)}{{}}"
            case "pointer_type" | "parenthesized_type" | "unary_expression":
                return self._type(node.named_children[0] if node.named_children else None)
            case "generic_type":
                return self._type(node.child_by_field_name("type"))
            case "slice_type" | "array_type" | "implicit_length_array_type":
                return f"{self._type(node.child_by_field_name('element'))}[]"
            case "map_type":  # ranging and indexing both yield the values
                return f"{self._type(node.child_by_field_name('value'))}[]"
        return UNKNOWN

    def _open_function(self, node: Node, scope: int) -> int:
        body = self.open_scope(ScopeKind.FUNCTION, scope)
        self.add_type_parameters(body, node.child_by_field_name("type_parameters"))
        for parameter in _parameters(node.child_by_field_name("parameters")):
            described = self._type(parameter.child_by_field_name("type"))
            if parameter.type == "variadic_parameter_declaration":
                described += "[]"
            for name in parameter.children_by_field_name("name"):
                self.bind(body, text(name), described, declared=True)
        for result in _parameters(node.child_by_field_name("result")):
            for name in result.children_by_field_name("name"):
                described = self._type(result.child_by_field_name("type"))
                self.bind(body, text(name), described, declared=True)
        return body

    def _returned_type(self, node: Node) -> str:
        """Describe the first result, the one a multiple assignment keeps."""

        result = node.child_by_field_name("result")
        if result is not None and result.type == "parameter_list":
            first = next(_parameters(result), None)
            result = first.child_by_field_name("type") if first is not None else None
        return self._type(result)

    def _visit_function(self, node: Node, scope: int) -> int:
        body = self._open_function(node, scope)
        name = text(node.child_by_field_name("name"))
        self.define(scope, name, node, body, self._returned_type(node))
        return body

    def _visit_method(self, node: Node, scope: int) -> int:
        body = self._open_function(node, scope)
        receiver = next(_parameters(node.child_by_field_name("receiver")), None)
        if receiver is None:
            return body
        described = self._type(receiver.child_by_field_name("type"))
        for name in receiver.children_by_field_name("name"):
            self.bind(body, text(name), described, declared=True)
        owner = self.class_scope(scope, described.removesuffix("{}"))
        name = text(node.child_by_field_name("name"))
        self.define(owner, name, node, body, self._returned_type(node))
        return body

    def _visit_function_literal(self, node: Node, scope: int) -> int:
        return self._open_function(node, scope)

    def _visit_type(self, node: Node, scope: int) -> int | None:
        owner = self.class_scope(scope, text(node.child_by_field_name("name")))
        self.add_type_parameters(owner, node.child_by_field_name("type_parameters"))
        definition = node.child_by_field_name("type")
        if definition is None:
            return None
        for fields in children_of_type(definition, "field_declaration_list"):
            for field in children_of_type(fields, "field_declaration"):
                described = self._type(field.child_by_field_name("type"))
                names = [text(name) for name in field.children_by_field_name("name")]
                if not names:  # an embedded type also promotes its members
                    self.add_base(owner, described.removesuffix("{}"))
                    names = [described.removesuffix("{}").rpartition(".")[2]]
                for name in names:
                    self.bind(owner, name, described, declared=True)
        for element in children_of_type(definition, "type_elem"):
            for embedded in element.named_children:
                self.add_base(owner, self._type(embedded).removesuffix("{}"))
        return None

    def _visit_alias(self, node: Node, scope: int) -> None:
        described = self._type(node.child_by_field_name("type"))
        value = described.removesuffix("{}") if described.endswith("{}") else UNKNOWN
        self.bind(scope, text(node.child_by_field_name("name")), value)

    def _visit_variable(self, node: Node, scope: int) -> None:
        names = node.children_by_field_name("name")
        annotation = node.child_by_field_name("type")
        if annotation is not None:
            for name in names:
                self.bind(scope, text(name), self._type(annotation), declared=True)
        else:
            self._bind_values(names, node.child_by_field_name("value"), scope)

    def _visit_short_variable(self, node: Node, scope: int) -> None:
        left = node.child_by_field_name("left")
        names = left.named_children if left is not None else []
        self._bind_values(names, node.child_by_field_name("right"), scope)

    def _bind_values(self, names: list[Node], right: Node | None, scope: int) -> None:
        values = right.named_children if right is not None else []
        for index, name in enumerate(names):
            # ``value, err := call()`` describes ``value`` only.
            known = index < len(values) and (len(values) == len(names) or index == 0)
            self._bind_variable(scope, name, self.expression(values[index]) if known else UNKNOWN)

    def _bind_variable(self, scope: int, name: Node, value: str = UNKNOWN) -> None:
        if name.type == "identifier" and text(name) != "_":
            self.bind(scope, text(name), value)

    def _visit_range(self, node: Node, scope: int) -> None:
        left = node.child_by_field_name("left")
        if left is None or not any(child.type == ":=" for child in node.children):
            return
        element = f"{self.expression(node.child_by_field_name('right'))}[i]"
        for index, name in enumerate(left.named_children):
            self._bind_variable(scope, name, element if index == 1 else UNKNOWN)

    def _visit_binding_clause(self, node: Node, scope: int) -> None:
        """Bind the variable of a type switch or a channel receive."""

        for field in ("alias", "left"):
            names = node.child_by_field_name(field)
            for name in names.named_children if names is not None else ():
                self._bind_variable(scope, name)

    def _visit_package(self, node: Node, scope: int) -> None:
        self.package = text(next(children_of_type(node, "package_identifier"), None))

    def _visit_import(self, node: Node, scope: int) -> None:
        path = text(node.child_by_field_name("path")).strip('"`')
        alias = node.child_by_field_name("name")
        if alias is None:  # the name is in the package clause of that package
            self.bind_import(scope, path, ImportSource(path))
        elif alias.type == "dot":
            self.bind_import(scope, STAR, ImportSource(path, STAR))
        elif alias.type == "package_identifier":
            self.bind_import(scope, text(alias), ImportSource(path))

    visitors = {
        "function_declaration": _visit_function,
        "method_declaration": _visit_method,
        "func_literal": _visit_function_literal,
        "type_spec": _visit_type,
        "type_alias": _visit_alias,
        "var_spec": _visit_variable,
        "const_spec": _visit_variable,
        "short_var_declaration": _visit_short_variable,
        "range_clause": _visit_range,
        "type_switch_statement": _visit_binding_clause,
        "receive_statement": _visit_binding_clause,
        "package_clause": _visit_package,
        "import_spec": _visit_import,
    }
