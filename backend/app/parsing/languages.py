"""Registry of the source languages the parser understands.

Each supported language is described by exactly one :class:`LanguageSpec`.
Supported extensions, parsers, compiled queries, parse locks and every
language-specific node type the parser inspects are derived from
:data:`LANGUAGES`, so supporting a new language means adding one entry here
plus its grammar package in ``backend/requirements.txt`` and a sample in
``tests/test_parser_service.py``. How a language binds names is described by a
reader in ``app/parsing/symbols``.
"""

from collections.abc import Callable
from dataclasses import dataclass, replace
from types import MappingProxyType

import tree_sitter_go
import tree_sitter_java
import tree_sitter_javascript
import tree_sitter_python
import tree_sitter_typescript

from app.parsing.symbols.builder import SymbolReader
from app.parsing.symbols.go import GoSymbolReader
from app.parsing.symbols.java import JavaSymbolReader
from app.parsing.symbols.javascript import JavaScriptSymbolReader
from app.parsing.symbols.python import PythonSymbolReader


@dataclass(frozen=True, slots=True)
class LanguageSpec:
    """Everything the parser needs to know about one Tree-sitter grammar.

    Queries use the captures ``@name`` and ``@definition`` for function
    definitions, ``@call`` for the called name, and ``@name`` for classes.
    ``variables_query`` captures the smallest node that gives a value as
    ``@definition`` and the name or destructuring pattern it binds as
    ``@target``. Optional ``@scope`` anchors the lookup of enclosing scopes.
    A ``@computed`` name may expose only its static ``@literal``, if any.
    Definitions must expose their parameters and body as the grammar fields
    ``parameters`` and ``body``; the other fields the parser reads are set here.
    """

    name: str
    """Language recorded on parsed files and in function identities."""
    extensions: tuple[str, ...]
    """Lowercase file suffixes, including the leading dot."""
    grammar: Callable[[], object]
    """Returns the grammar's precompiled language pointer."""
    function_definitions_query: str
    function_calls_query: str
    class_definitions_query: str
    variables_query: str
    symbol_reader: type[SymbolReader]
    """Reads the scopes, imports and types that calls are resolved with."""
    scope_node_types: frozenset[str]
    """Named enclosing nodes that contribute to a qualified name."""
    call_node_types: frozenset[str]
    """Nodes that represent a whole call expression."""
    anonymous_function_node_types: frozenset[str]
    """Unnamed functions whose calls are not attributed to the enclosing one."""
    local_scope_node_types: frozenset[str]
    """Nodes that run code, so variables declared inside them are local."""
    class_body_node_types: frozenset[str]
    """Nodes whose variables are class attributes; any others are constants."""
    variable_scope_node_types: frozenset[str] = frozenset()
    """Scopes that qualify only variables, keeping function identities stable."""
    variable_statement_node_types: frozenset[str] = frozenset()
    """Statements whose declarators share a single source span."""
    variable_pattern_node_types: frozenset[str] = frozenset()
    """Nodes that bind several names, or wrap one, in a single declaration."""
    dependent_variables_query: str | None = None
    """Captures as ``@dependent`` what makes a value depend on its group."""
    variable_group_node_types: frozenset[str] = frozenset()
    """Groups kept whole when they contain a ``@dependent`` node."""
    assigned_function_node_types: frozenset[str] = frozenset()
    """Definitions whose parameters and body live on their ``value`` field."""
    receiver_method_node_types: frozenset[str] = frozenset()
    """Definitions qualified by the type named in their ``receiver`` field."""
    optional_body_node_types: frozenset[str] = frozenset()
    """Definitions that are executable even when they have no body node.

    Any other definition without a body is a declaration-only signature.
    """
    scope_name_fields: tuple[str, ...] = ("name",)
    """Fields that can name a scope node; the first one present is used."""
    call_target_field: str = "function"
    """Call node field holding the called expression."""
    call_receiver_field: str | None = None
    """Call node field holding the receiver, unless the target includes it."""


PYTHON = LanguageSpec(
    name="python",
    extensions=(".py",),
    grammar=tree_sitter_python.language,
    function_definitions_query="""
(function_definition
  name: (identifier) @name) @definition
""",
    function_calls_query="""
(call
  function: (identifier) @call)

(call
  function: (attribute
    attribute: (identifier) @call))
""",
    class_definitions_query="""
(class_definition
  name: (identifier) @name)
""",
    variables_query="""
([
  (assignment
    left: [(identifier) (pattern_list) (tuple_pattern) (list_pattern)] @target)
  (augmented_assignment
    left: (identifier) @target)
] @definition)
""",
    symbol_reader=PythonSymbolReader,
    scope_node_types=frozenset({"class_definition", "function_definition"}),
    call_node_types=frozenset({"call"}),
    anonymous_function_node_types=frozenset({"lambda"}),
    local_scope_node_types=frozenset({"function_definition"}),
    class_body_node_types=frozenset({"class_definition"}),
    variable_pattern_node_types=frozenset(
        {"pattern_list", "tuple_pattern", "list_pattern", "list_splat_pattern"}
    ),
)

JAVASCRIPT = LanguageSpec(
    name="javascript",
    extensions=(".js", ".jsx"),
    grammar=tree_sitter_javascript.language,
    function_definitions_query="""
(function_declaration
  name: (identifier) @name) @definition

(generator_function_declaration
  name: (identifier) @name) @definition

(method_definition
  name: (property_identifier) @name) @definition

(variable_declarator
  name: (identifier) @name
  value: [(arrow_function) (function_expression)]) @definition
""",
    function_calls_query="""
(call_expression
  function: (identifier) @call)

(call_expression
  function: (member_expression
    property: (property_identifier) @call))
""",
    class_definitions_query="""
(class_declaration
  name: (identifier) @name)
""",
    variables_query="""
(variable_declaration (variable_declarator name: (_) @target) @definition)

(program
  (lexical_declaration (variable_declarator name: (_) @target) @definition))

(export_statement
  (lexical_declaration (variable_declarator name: (_) @target) @definition))

(field_definition
  property: [(property_identifier) (private_property_identifier) (number)] @target) @definition

(field_definition
  property: (computed_property_name
    (string (string_fragment) @literal)?) @target @computed) @definition

(field_definition
  property: (string (string_fragment) @target)) @definition
""",
    symbol_reader=JavaScriptSymbolReader,
    scope_node_types=frozenset(
        {
            "class_declaration",
            "function_declaration",
            "generator_function_declaration",
            "method_definition",
            "variable_declarator",
        }
    ),
    call_node_types=frozenset({"call_expression"}),
    anonymous_function_node_types=frozenset(
        {"arrow_function", "function_expression", "generator_function"}
    ),
    local_scope_node_types=frozenset(
        {
            "function_declaration",
            "generator_function_declaration",
            "method_definition",
            "arrow_function",
            "function_expression",
            "generator_function",
            "class_static_block",
        }
    ),
    class_body_node_types=frozenset({"class_body"}),
    variable_pattern_node_types=frozenset(
        {
            "object_pattern",
            "array_pattern",
            "pair_pattern",
            "rest_pattern",
            "assignment_pattern",
            "object_assignment_pattern",
        }
    ),
    variable_statement_node_types=frozenset(
        {"lexical_declaration", "variable_declaration"}
    ),
    assigned_function_node_types=frozenset({"variable_declarator"}),
)

TYPESCRIPT = LanguageSpec(
    name="typescript",
    extensions=(".ts",),
    grammar=tree_sitter_typescript.language_typescript,
    function_definitions_query="""
(function_signature
  name: (identifier) @name) @definition

(function_declaration
  name: (identifier) @name) @definition

(generator_function_declaration
  name: (identifier) @name) @definition

(method_definition
  name: (property_identifier) @name) @definition

(method_signature
  name: (property_identifier) @name) @definition

(variable_declarator
  name: (identifier) @name
  value: [(arrow_function) (function_expression)]) @definition
""",
    function_calls_query="""
(call_expression
  function: (identifier) @call)

(call_expression
  function: (member_expression
    property: (property_identifier) @call))
""",
    class_definitions_query="""
(class_declaration
  name: (type_identifier) @name)

(abstract_class_declaration
  name: (type_identifier) @name)
""",
    variables_query="""
(variable_declaration (variable_declarator name: (_) @target) @definition)

(program
  (lexical_declaration (variable_declarator name: (_) @target) @definition))

(export_statement
  (lexical_declaration (variable_declarator name: (_) @target) @definition))

(ambient_declaration
  (lexical_declaration (variable_declarator name: (_) @target) @definition))

(internal_module
  body: (statement_block
    (lexical_declaration (variable_declarator name: (_) @target) @definition)))

((method_definition
   name: (property_identifier) @method
   parameters: (formal_parameters
     [(required_parameter
        [(accessibility_modifier) "readonly"] pattern: (identifier) @target)
      (optional_parameter
        [(accessibility_modifier) "readonly"] pattern: (identifier) @target)] @definition)
 ) @scope
 (#eq? @method "constructor"))

(public_field_definition
  name: [(property_identifier) (private_property_identifier) (number)] @target) @definition

(public_field_definition
  name: (computed_property_name
    (string (string_fragment) @literal)?) @target @computed) @definition

(public_field_definition
  name: (string (string_fragment) @target)) @definition

(enum_assignment
  name: (property_identifier) @target) @definition

(enum_assignment
  name: (string (string_fragment) @target)) @definition

(enum_declaration
  (enum_body name: (property_identifier) @target @scope)) @definition

(enum_declaration
  (enum_body name: (string (string_fragment) @target @scope))) @definition
""",
    symbol_reader=JavaScriptSymbolReader,
    scope_node_types=frozenset(
        {
            "class_declaration",
            "abstract_class_declaration",
            "interface_declaration",
            "internal_module",
            "function_declaration",
            "generator_function_declaration",
            "method_definition",
            "function_signature",
            "method_signature",
            "variable_declarator",
        }
    ),
    call_node_types=frozenset({"call_expression"}),
    anonymous_function_node_types=frozenset(
        {"arrow_function", "function_expression", "generator_function"}
    ),
    local_scope_node_types=frozenset(
        {
            "function_declaration",
            "generator_function_declaration",
            "method_definition",
            "arrow_function",
            "function_expression",
            "generator_function",
            "class_static_block",
        }
    ),
    class_body_node_types=frozenset({"class_body", "enum_body"}),
    variable_scope_node_types=frozenset({"enum_declaration"}),
    variable_pattern_node_types=frozenset(
        {
            "object_pattern",
            "array_pattern",
            "pair_pattern",
            "rest_pattern",
            "assignment_pattern",
            "object_assignment_pattern",
        }
    ),
    variable_statement_node_types=frozenset(
        {"lexical_declaration", "variable_declaration"}
    ),
    assigned_function_node_types=frozenset({"variable_declarator"}),
)

# TSX is TypeScript's grammar with JSX; it shares every query and node type.
TSX = replace(
    TYPESCRIPT,
    name="tsx",
    extensions=(".tsx",),
    grammar=tree_sitter_typescript.language_tsx,
)

GO = LanguageSpec(
    name="go",
    extensions=(".go",),
    grammar=tree_sitter_go.language,
    function_definitions_query="""
(function_declaration
  name: (identifier) @name) @definition

(method_declaration
  name: (field_identifier) @name) @definition
""",
    function_calls_query="""
(call_expression
  function: (identifier) @call)

(call_expression
  function: (selector_expression
    field: (field_identifier) @call))
""",
    class_definitions_query="""
(type_spec
  name: (type_identifier) @name
  type: [(struct_type) (interface_type)])
""",
    variables_query="""
((const_spec (identifier) @target) @definition (#not-eq? @target "_"))

((var_spec name: (identifier) @target) @definition (#not-eq? @target "_"))

((field_declaration name: (field_identifier) @target) @definition (#not-eq? @target "_"))

(field_declaration
  !name
  type: [
    (type_identifier) @target
    (qualified_type name: (type_identifier) @target)
    (generic_type type: (type_identifier) @target)
    (generic_type type: (qualified_type name: (type_identifier) @target))
  ]) @definition
""",
    symbol_reader=GoSymbolReader,
    scope_node_types=frozenset({"function_declaration", "method_declaration"}),
    call_node_types=frozenset({"call_expression"}),
    anonymous_function_node_types=frozenset({"func_literal"}),
    local_scope_node_types=frozenset(
        {"function_declaration", "method_declaration", "func_literal"}
    ),
    class_body_node_types=frozenset({"field_declaration_list"}),
    variable_scope_node_types=frozenset(
        {"type_spec", "type_alias", "var_spec", "field_declaration"}
    ),
    # iota counts positions, and an omitted value repeats the previous one.
    dependent_variables_query="""
(iota) @dependent

(const_spec !value) @dependent
""",
    variable_group_node_types=frozenset({"const_declaration"}),
    receiver_method_node_types=frozenset({"method_declaration"}),
)

JAVA = LanguageSpec(
    name="java",
    extensions=(".java",),
    grammar=tree_sitter_java.language,
    function_definitions_query="""
(method_declaration
  name: (identifier) @name
  body: (block)) @definition

(constructor_declaration
  name: (identifier) @name
  body: (constructor_body)) @definition
""",
    function_calls_query="""
(method_invocation
  name: (identifier) @call)
""",
    class_definitions_query="""
(class_declaration
  name: (identifier) @name)
""",
    variables_query="""
([
  (field_declaration declarator: (variable_declarator name: (identifier) @target))
  (constant_declaration declarator: (variable_declarator name: (identifier) @target))
  (enum_constant name: (identifier) @target)
] @definition)
""",
    symbol_reader=JavaSymbolReader,
    scope_node_types=frozenset(
        {
            "class_declaration",
            "interface_declaration",
            "record_declaration",
            "method_declaration",
            "constructor_declaration",
            "variable_declarator",
        }
    ),
    call_node_types=frozenset({"method_invocation"}),
    anonymous_function_node_types=frozenset({"lambda_expression"}),
    local_scope_node_types=frozenset(
        {"block", "constructor_body", "lambda_expression"}
    ),
    class_body_node_types=frozenset(
        {"class_body", "interface_body", "enum_body", "annotation_type_body"}
    ),
    variable_scope_node_types=frozenset(
        {"enum_declaration", "enum_constant", "annotation_type_declaration"}
    ),
    call_target_field="name",
    call_receiver_field="object",
)

LANGUAGES: tuple[LanguageSpec, ...] = (PYTHON, JAVASCRIPT, TYPESCRIPT, TSX, GO, JAVA)

LANGUAGE_BY_EXTENSION: MappingProxyType[str, LanguageSpec] = MappingProxyType(
    {extension: spec for spec in LANGUAGES for extension in spec.extensions}
)
if len({spec.name for spec in LANGUAGES}) != len(LANGUAGES) or len(
    LANGUAGE_BY_EXTENSION
) != sum(len(spec.extensions) for spec in LANGUAGES):
    raise RuntimeError("Language names and extensions must be unique")

SUPPORTED_EXTENSIONS: dict[str, str] = {
    extension: spec.name for extension, spec in LANGUAGE_BY_EXTENSION.items()
}
