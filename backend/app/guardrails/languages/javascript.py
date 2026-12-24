"""JavaScript and TypeScript imports: extraction, and Node/TypeScript resolution.

Edges found here can block a merge, so anything that is not certain stays
``UNRESOLVED``: a missing edge costs far less than a wrong one.
"""

from __future__ import annotations

import json
import posixpath
import re
from collections.abc import Iterator
from dataclasses import dataclass, replace
from functools import cached_property, lru_cache
from typing import Any

import tree_sitter_javascript
import tree_sitter_typescript
import yaml
from tree_sitter import Language, Node, Parser, Query, QueryCursor

from app.guardrails.model import (
    FileFacts,
    ImportKind,
    RawImport,
    Resolution,
    ResolutionStatus,
    ResolverContext,
)

EXTERNAL = Resolution(ResolutionStatus.EXTERNAL)
UNRESOLVED = Resolution(ResolutionStatus.UNRESOLVED)

# --- Extraction -------------------------------------------------------------

_IMPORTS_QUERY = """
(import_statement) @static
(export_statement source: (string)) @static
(call_expression function: (import)) @dynamic
(call_expression function: (identifier) @name (#eq? @name "require")) @require
(decorator) @decorator
"""
# `import type from "x"` imports a default binding that is called `type`.
_TYPE_STATEMENT = re.compile(
    r"""^(?:import|export)\s+type(?:of)?\b(?!\s*(?:,|=|from\s*["']))"""
)
_TYPE_SPECIFIER = re.compile(r"^type(?:of)?\s+(?!as\b)")
_TYPESCRIPT = {".ts", ".tsx", ".mts", ".cts"}
_PROMISE_METHODS = {b"then", b"catch", b"finally"}
_TYPE_CONTEXTS = {
    "type_annotation",
    "type_arguments",
    "type_alias_declaration",
    "type_query",
    "interface_declaration",
}
_GENERATED = re.compile(rb"(?<![\w-])@generated\b|Code generated|DO NOT EDIT")


@lru_cache(maxsize=None)
def _parser(grammar: str) -> tuple[Parser, Query]:
    pointer = {
        "javascript": tree_sitter_javascript.language,
        "typescript": tree_sitter_typescript.language_typescript,
        "tsx": tree_sitter_typescript.language_tsx,
    }[grammar]()
    language = Language(pointer)
    return Parser(language), Query(language, _IMPORTS_QUERY)


def _parse(extension: str, source: bytes) -> tuple[Node, Query]:
    if extension in {".ts", ".mts", ".cts"}:
        grammar = "typescript"
    else:
        grammar = "tsx" if extension == ".tsx" else "javascript"
    parser, query = _parser(grammar)
    root = parser.parse(source).root_node
    if grammar == "javascript" and root.has_error:
        # Usually Flow annotations, which the TSX grammar mostly understands.
        parser, query = _parser("tsx")
        root = parser.parse(source).root_node
    return root, query


def _text(node: Node) -> str:
    return (node.text or b"").decode("utf-8", "replace")


def _literal(node: Node | None) -> str | None:
    """The value of a string, or of a template without substitutions."""
    if node is None or node.type not in {"string", "template_string"}:
        return None
    if any(child.type == "template_substitution" for child in node.named_children):
        return None
    return _text(node)[1:-1] or None


def _static_specifier(node: Node) -> str | None:
    source = node.child_by_field_name("source")
    if source is None:  # import x = require("x")
        for child in node.named_children:
            if child.type == "import_require_clause":
                source = child.child_by_field_name("source")
    return _literal(source)


def _static_kind(node: Node) -> ImportKind:
    if _TYPE_STATEMENT.match(_text(node)):
        return ImportKind.TYPE_ONLY
    parent = node.parent
    while parent is not None:
        if parent.type == "ambient_declaration":  # declare module "x" { ... }
            return ImportKind.TYPE_ONLY
        parent = parent.parent

    specifiers: list[Node] = []
    for clause in node.named_children:
        if clause.type == "import_clause":
            for part in clause.named_children:
                if part.type in {"identifier", "namespace_import"}:
                    return ImportKind.RUNTIME
                if part.type == "named_imports":
                    specifiers += part.named_children
        elif clause.type == "export_clause":
            specifiers += clause.named_children
    specifiers = [item for item in specifiers if item.type.endswith("_specifier")]
    if specifiers and all(_TYPE_SPECIFIER.match(_text(item)) for item in specifiers):
        return ImportKind.TYPE_ONLY
    return ImportKind.RUNTIME


def _dynamic_kind(call: Node) -> ImportKind:
    """Tell the type ``import("x").T`` from the expression ``import("x")``.

    The grammar has no node for import types and sometimes parses them as
    expressions, so the surrounding shape decides.
    """
    parent = call.parent
    if parent is None:
        return ImportKind.RUNTIME
    if parent.type == "member_expression":
        name = parent.child_by_field_name("property")
        if name is not None and name.text not in _PROMISE_METHODS:
            return ImportKind.TYPE_ONLY
    if parent.type == "unary_expression" and _text(parent).startswith("typeof"):
        return ImportKind.TYPE_ONLY
    # Every node between a type context and its import type is part of the type.
    while parent is not None and not parent.type.endswith(("statement", "function")):
        if parent.type in _TYPE_CONTEXTS:
            return ImportKind.TYPE_ONLY
        parent = parent.parent
    return ImportKind.RUNTIME


def _call_specifier(call: Node) -> str | None:
    arguments = call.child_by_field_name("arguments")
    if arguments is None or arguments.type != "arguments":
        return None
    values = [node for node in arguments.named_children if node.type != "comment"]
    return _literal(values[0]) if values else None


def _is_generated(root: Node) -> bool:
    for node in root.children:
        if node.type == "comment":
            if _GENERATED.search(node.text or b""):
                return True
        elif node.type != "hash_bang_line":
            return False
    return False


# Names that are not references: keys, labels, text.
_INERT_NODES = {
    "property_identifier",
    "private_property_identifier",
    "statement_identifier",
    "comment",
    "string_fragment",
    "jsx_text",
    "regex_pattern",
}
_CLASSES = {"class", "class_declaration", "abstract_class_declaration"}
_TYPE_DECLARATIONS = _CLASSES | {
    "interface_declaration",
    "type_alias_declaration",
    "type_parameter",
    "mapped_type_clause",
}
_QUALIFIED_NAMES = {
    "member_expression",
    "nested_identifier",
    "instantiation_expression",
}
# Compiled JSX may call these although the source never mentions them.
_JSX_FACTORIES = {b"React", b"Fragment", b"h", b"jsx", b"createElement"}
_WORD = re.compile(rb"[A-Za-z_$\x80-\xff][\w$\x80-\xff]*")
_JSX_PRAGMA = re.compile(rb"@jsx(?:Frag)?\s+([\w$]+)")


def _bound_names(statement: Node) -> list[bytes]:
    """Local names of an import, without inline ``type`` specifiers."""
    names: list[Node | None] = []
    for clause in statement.named_children:
        if clause.type != "import_clause":
            continue
        for part in clause.named_children:
            if part.type == "identifier":
                names.append(part)
            elif part.type == "namespace_import":
                names += part.named_children
            elif part.type == "named_imports":
                names += [
                    item.child_by_field_name("alias")
                    or item.child_by_field_name("name")
                    for item in part.named_children
                    if item.type == "import_specifier"
                    and not _TYPE_SPECIFIER.match(_text(item))
                ]
    return [node.text for node in names if node is not None and node.text]


def _is_type_reference(node: Node) -> bool:
    parent = node.parent
    if parent is None:
        return False
    if node.type == "type_identifier":
        if parent.type in {"infer_type", "extends_clause"}:
            return False
        declared = parent.type in _TYPE_DECLARATIONS
        return not declared or parent.child_by_field_name("name") != node
    if node.type != "identifier":
        return False
    # Left are `typeof x.y` and the namespace of `x.y.T`. Anything else, such as a
    # parameter name inside a function type, counts as a value to stay safe.
    while parent is not None and parent.type in _QUALIFIED_NAMES:
        parent = parent.parent
    if parent is None:
        return False
    return parent.type in {"type_query", "nested_type_identifier"}


def _decorated_classes(decorators: list[Node]) -> set[int]:
    """Ids of classes with a decorator on them, a member or a parameter."""
    classes: set[int] = set()
    for decorator in decorators:
        node = decorator.parent
        while node is not None and node.type not in _CLASSES | {"export_statement"}:
            node = node.parent
        if node is not None and node.type == "export_statement":
            node = node.child_by_field_name("declaration")
        if node is not None:
            classes.add(node.id)
    return classes


def _is_reflected(node: Node, decorated: set[int]) -> bool:
    """Whether ``emitDecoratorMetadata`` could keep this type at run time."""
    annotated = False
    parent = node.parent
    while parent is not None:
        annotated = annotated or parent.type == "type_annotation"
        if annotated and parent.id in decorated:
            return True
        parent = parent.parent
    return False


def _type_only_names(
    root: Node, source: bytes, statements: list[Node], decorators: list[Node]
) -> set[bytes]:
    """Imported names that are used, and only where the compiler erases them."""
    names = {name for statement in statements for name in _bound_names(statement)}
    if b"/>" in source or b"</" in source:
        names -= _JSX_FACTORIES
        names.difference_update(_JSX_PRAGMA.findall(source))
    if not names:
        return set()
    code = bytearray(source)
    for statement in statements:
        start, end = statement.start_byte, statement.end_byte
        code[start:end] = b" " * (end - start)
    decorated = _decorated_classes(decorators)
    types: set[bytes] = set()
    values: set[bytes] = set()
    # Searching the text first avoids a Python object for every identifier.
    for match in _WORD.finditer(code):
        name = match[0]
        if name not in names or name in values:
            continue
        node = root.descendant_for_byte_range(*match.span())
        if node is None or node.type in _INERT_NODES:
            continue
        parent = node.parent
        if node.type == "type_identifier" and parent is not None:
            if parent.type == "nested_type_identifier":  # the T of `ns.T`
                continue
        erased = (
            (node.start_byte, node.end_byte) == match.span()
            and _is_type_reference(node)
            and not (decorated and _is_reflected(node, decorated))
        )
        (types if erased else values).add(name)
    return types - values


def _extract(extension: str, source: bytes) -> FileFacts:
    root, query = _parse(extension, source)
    captures = QueryCursor(query).captures(root)
    found: list[tuple[Node, str, ImportKind]] = []
    for node in captures.get("static", []):
        if specifier := _static_specifier(node):
            found.append((node, specifier, _static_kind(node)))
    for node in captures.get("dynamic", []):
        if specifier := _call_specifier(node):
            found.append((node, specifier, _dynamic_kind(node)))
    for node in captures.get("require", []):
        if specifier := _call_specifier(node):
            found.append((node, specifier, ImportKind.RUNTIME))
    found.sort(key=lambda item: item[0].start_byte)

    erased: set[bytes] = set()
    # A syntax error may hide a value use, so such files keep what is written.
    if extension in _TYPESCRIPT and not root.has_error:
        statements = [
            node
            for node, _, kind in found
            if node.type == "import_statement" and kind is ImportKind.RUNTIME
        ]
        if statements:
            decorators = captures.get("decorator", [])
            erased = _type_only_names(root, source, statements, decorators)

    imports: list[RawImport] = []
    for node, specifier, kind in found:
        if erased and node.type == "import_statement" and kind is ImportKind.RUNTIME:
            names = _bound_names(node)
            if names and erased.issuperset(names):
                kind = ImportKind.TYPE_ONLY
        statement = " ".join(_text(node).split())
        line = node.start_point[0] + 1
        imports.append(RawImport(specifier, line, statement, kind=kind))
    return FileFacts(imports=tuple(imports), generated=_is_generated(root))


# --- Paths and configuration files ------------------------------------------

_EXTENSIONS = (
    ".ts",
    ".tsx",
    ".d.ts",
    ".js",
    ".jsx",
    ".mts",
    ".cts",
    ".d.mts",
    ".d.cts",
    ".mjs",
    ".cjs",
    ".json",
)
# TypeScript sources import the name of the file they will be compiled to.
_COMPILED_FROM = {
    ".js": (".ts", ".tsx", ".d.ts", ".jsx"),
    ".jsx": (".tsx", ".d.ts"),
    ".mjs": (".mts", ".d.mts"),
    ".cjs": (".cts", ".d.cts"),
}
_JSON_NOISE = re.compile(r'("(?:\\.|[^"\\])*")|//[^\n]*|/\*.*?\*/', re.DOTALL)
_JSON_TRAILING_COMMA = re.compile(r'("(?:\\.|[^"\\])*")|,(?=\s*[}\]])')


def _join(directory: str, value: str) -> str | None:
    """Join and normalise. None when the result leaves the repository."""
    path = posixpath.normpath(posixpath.join(directory, value))
    if path == ".":
        return ""
    return None if path == ".." or path.startswith(("../", "/")) else path


def _ancestors(directory: str) -> Iterator[str]:
    """The directory itself, then each parent up to the repository root."""
    while directory:
        yield directory
        directory = posixpath.dirname(directory)
    yield ""


def _within(path: str, directory: str) -> bool:
    return not directory or path == directory or path.startswith(directory + "/")


def _parse_json(source: bytes) -> dict[str, Any] | None:
    """Parse JSON that may contain comments and trailing commas."""
    text = source.decode("utf-8-sig", "replace")
    try:
        value = json.loads(text)
    except (ValueError, RecursionError):
        text = _JSON_NOISE.sub(lambda match: match[1] or " ", text)
        text = _JSON_TRAILING_COMMA.sub(lambda match: match[1] or "", text)
        try:
            value = json.loads(text)
        except (ValueError, RecursionError):
            return None
    return value if isinstance(value, dict) else None


def _strings(value: object) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, list):
        return [item for item in value if isinstance(item, str)]
    return []


def _mapping(value: object) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _match_pattern(patterns: dict[str, Any], name: str) -> tuple[str, str] | None:
    """The winning key and what its ``*`` stands for: exact, then longest prefix."""
    if name in patterns and "*" not in name:
        return name, ""
    best: tuple[str, str] | None = None
    best_length = -1
    for pattern in patterns:
        prefix, star, suffix = pattern.partition("*")
        if (
            star
            and len(prefix) > best_length
            and len(name) >= len(prefix) + len(suffix)
            and name.startswith(prefix)
            and name.endswith(suffix)
        ):
            best = pattern, name[len(prefix) : len(name) - len(suffix)]
            best_length = len(prefix)
    return best


@dataclass(frozen=True, slots=True)
class _Located:
    """A config value with the directory of the file that states it."""

    directory: str
    value: Any

    def path(self, value: str, project: str) -> str | None:
        if value.startswith("${configDir}"):
            return _join(project, "." + value.removeprefix("${configDir}"))
        return _join(self.directory, value)


@dataclass(frozen=True, slots=True)
class _TsConfig:
    directory: str = ""
    base_url: _Located | None = None
    paths: _Located | None = None
    references: tuple[str, ...] = ()
    incomplete: bool = False  # part of it is unreadable or not in the repository

    def base_directory(self) -> str | None:
        if self.base_url is None:
            return None
        return self.base_url.path(self.base_url.value, self.directory)

    def alias_targets(self, pattern: str, star: str) -> list[str]:
        """Candidate paths of an alias, in the order TypeScript tries them."""
        assert self.paths is not None
        base = self.base_directory()
        targets = []
        for value in _strings(self.paths.value.get(pattern)):
            value = value.replace("*", star, 1)
            if base is None or value.startswith("${configDir}"):
                target = self.paths.path(value, self.directory)
            else:
                target = _join(base, value)
            if target is not None:
                targets.append(target)
        return targets


# --- Workspace packages -----------------------------------------------------

_BUILT_DIRECTORIES = {"dist", "build", "lib", "out", "output", "esm", "cjs", "es"}
_BUILT_FORMATS = {"esm", "cjs", "es", "types", "node", "browser"}
_BUILT_EXTENSION = re.compile(r"(?:\.(?:esm|cjs|umd|min))?(?:\.d)?\.[cm]?[jt]sx?$")
_DEPENDENCY_FIELDS = (
    "dependencies",
    "devDependencies",
    "peerDependencies",
    "optionalDependencies",
)
_LOCAL_PROTOCOLS = ("workspace:", "link:", "file:", "portal:")


@dataclass(frozen=True, slots=True)
class _Package:
    directory: str
    manifest: dict[str, Any]
    roots: tuple[str, ...] = ()  # workspaces it belongs to

    @property
    def manifest_path(self) -> str:
        return posixpath.join(self.directory, "package.json")


def _workspace_glob(pattern: str) -> re.Pattern[str] | None:
    """Compile a workspace glob to match a directory written with a final slash."""
    pattern = pattern.removeprefix("./").strip("/")
    expression = ""
    for segment in pattern.split("/"):
        if segment == "**":
            expression += "(?:[^/]+/)*"
        elif segment not in {"", "."}:
            symbols = {"*": "[^/]*", "?": "[^/]", "{": "(?:", "}": ")", ",": "|"}
            expression += "".join(symbols.get(c, re.escape(c)) for c in segment) + "/"
    try:
        return re.compile(expression)
    except re.error:
        return None


def _is_workspace_link(wanted: str, version: object, from_member: bool) -> bool:
    """Whether a dependency range is met by the workspace copy of the package.

    Package managers fetch the published package when the range does not match.
    """
    if wanted.startswith(_LOCAL_PROTOCOLS):
        return True
    if wanted.startswith("npm:") or not from_member:
        return False
    number = r"(\d+)(?:\.(\d+))?(?:\.(\d+))?"
    range_match = re.fullmatch(rf"([\^~]?)v?{number}(?:[-+].*)?", wanted.strip())
    version_match = re.match(number, version) if isinstance(version, str) else None
    if range_match is None or version_match is None:
        return True
    operator, *required = range_match.groups()
    actual = version_match.groups()
    if operator == "^":
        precision = 1 if required[0] != "0" else 2
    else:
        precision = 2 if operator == "~" else 3
    return all(
        need is None or need == have
        for need, have in zip(required[:precision], actual, strict=False)
    )


def _condition_targets(
    value: object, conditions: tuple[str, ...] = ()
) -> list[tuple[int, str]]:
    """Flatten an ``exports`` value to ranked targets, sources before builds."""
    if isinstance(value, str):
        if any("source" in name or name == "src" for name in conditions):
            return [(0, value)]
        if any(name.startswith("types") for name in conditions):
            return [(3, value)]
        usual = {"import", "module", "require", "node", "default", "development"}
        return [(1 if usual.issuperset(conditions) else 2, value)]
    if isinstance(value, list):
        return [pair for item in value for pair in _condition_targets(item, conditions)]
    if isinstance(value, dict):
        return [
            pair
            for name, item in value.items()
            for pair in _condition_targets(item, (*conditions, name))
        ]
    return []


def _export_targets(exports: object, subpath: str) -> list[str]:
    if exports is None:
        return []
    if not isinstance(exports, dict) or not any(key[:1] in ".#" for key in exports):
        exports = {".": exports}
    match = _match_pattern(exports, subpath)
    if match is None:
        return []
    ranked = sorted(_condition_targets(exports[match[0]]), key=lambda pair: pair[0])
    return [target.replace("*", match[1]) for _, target in ranked]


# --- Resolution -------------------------------------------------------------

_PACKAGE_NAME = re.compile(r"(?:@[A-Za-z0-9_-][\w.-]*/)?[A-Za-z0-9_][\w.-]*")
_EXTERNAL_SCHEMES = ("node:", "bun:", "http:", "https:", "data:", "npm:", "jsr:")
_CONFIG_FILES = ("tsconfig.json", "jsconfig.json")
_NODE_BUILTINS = frozenset(
    """assert async_hooks buffer child_process cluster console constants crypto dgram
    diagnostics_channel dns domain events fs http http2 https inspector module net os
    path perf_hooks process punycode querystring readline repl stream string_decoder
    sys timers tls trace_events tty url util v8 vm wasi worker_threads zlib""".split()
)


def _split_package(specifier: str) -> tuple[str, str]:
    """``@scope/name/sub/path`` -> (``@scope/name``, ``sub/path``)."""
    parts = specifier.split("/")
    size = 2 if specifier.startswith("@") else 1
    return "/".join(parts[:size]), "/".join(parts[size:])


def _internal(target: str) -> Resolution:
    return Resolution(ResolutionStatus.INTERNAL, (target,))


class _JavaScriptResolver:
    def __init__(self, context: ResolverContext) -> None:
        self._paths = context.paths
        self._read = context.read
        self._memo: dict[tuple[str, str], Resolution] = {}
        self._json: dict[str, dict[str, Any] | None] = {}
        self._configs: dict[str, _TsConfig] = {}
        self._nearest_configs: dict[str, _TsConfig | None] = {}

    def resolve(self, source_path: str, raw: RawImport) -> Resolution:
        key = posixpath.dirname(source_path), raw.specifier
        result = self._memo.get(key)
        if result is None:
            result = self._memo[key] = self._resolve(*key)
        return result

    def _resolve(self, directory: str, specifier: str) -> Resolution:
        specifier = specifier.partition("?")[0]  # Vite: ./icon.svg?raw
        if not specifier or specifier.startswith("/") or re.search(r"[!\\]", specifier):
            return UNRESOLVED
        if specifier.split("/")[0] in {".", ".."}:
            path = _join(directory, specifier)
            only_directory = specifier.endswith(("/", "/.", "/..")) or path == ""
            only_directory = only_directory or specifier in {".", ".."}
            target = None
            if path is not None:
                target = (
                    self._probe_directory(path) if only_directory else self._probe(path)
                )
            return _internal(target) if target else UNRESOLVED
        if specifier.startswith(_EXTERNAL_SCHEMES):
            return EXTERNAL

        aliased = self._resolve_alias(directory, specifier)
        if aliased is not None:
            return aliased
        if specifier.startswith("#"):
            return self._resolve_package_import(directory, specifier)
        if _split_package(specifier)[0] in _NODE_BUILTINS:
            # Bundlers may prefer a package that shares its name with a builtin.
            known = _split_package(specifier)[0] in self._packages
            return UNRESOLVED if known else EXTERNAL
        workspace = self._resolve_workspace(directory, specifier)
        return workspace or self._classify_unknown(directory, specifier)

    # Files

    def _probe(self, path: str) -> str | None:
        """The file that ``path`` names, with Node and TypeScript inference."""
        return self._probe_file(path) or self._probe_directory(path)

    def _probe_file(self, path: str) -> str | None:
        if path in self._paths:
            return path
        stem, extension = posixpath.splitext(path)
        candidates = [path + suffix for suffix in _EXTENSIONS]
        candidates += [stem + suffix for suffix in _COMPILED_FROM.get(extension, ())]
        return next((item for item in candidates if item in self._paths), None)

    def _probe_directory(self, path: str) -> str | None:
        manifest = posixpath.join(path, "package.json")
        if manifest in self._paths:
            entry = self._entry(_Package(path, self._load_json(manifest) or {}))
            if entry:
                return entry
        return self._probe_index(path)

    def _probe_index(self, path: str) -> str | None:
        index = posixpath.join(path, "index")
        candidates = (index + suffix for suffix in _EXTENSIONS)
        return next((item for item in candidates if item in self._paths), None)

    def _load_json(self, path: str) -> dict[str, Any] | None:
        if path not in self._json:
            self._json[path] = _parse_json(self._read(path))
        return self._json[path]

    # tsconfig.json

    def _nearest_config(self, directory: str) -> _TsConfig | None:
        if directory not in self._nearest_configs:
            found = None
            for parent in _ancestors(directory):
                for name in _CONFIG_FILES:
                    path = posixpath.join(parent, name)
                    if found is None and path in self._paths:
                        found = self._config(path)
                if found:
                    break
            self._nearest_configs[directory] = found
        return self._nearest_configs[directory]

    def _config(self, path: str, chain: tuple[str, ...] = ()) -> _TsConfig:
        if path not in self._configs:
            config = self._load_config(path, (*chain, path))
            if chain:
                return config  # may be cut short by a cycle, so not worth caching
            self._configs[path] = config
        return self._configs[path]

    def _load_config(self, path: str, chain: tuple[str, ...]) -> _TsConfig:
        directory = posixpath.dirname(path)
        data = self._load_json(path)
        if data is None:
            return _TsConfig(directory, incomplete=True)
        config = _TsConfig(directory)
        for value in _strings(data.get("extends")):
            parent_path, certain = self._extended_path(directory, value)
            if parent_path is None or parent_path in chain:
                config = replace(config, incomplete=config.incomplete or not certain)
                continue
            parent = self._config(parent_path, chain)
            config = replace(
                config,
                base_url=parent.base_url or config.base_url,
                paths=parent.paths or config.paths,
                incomplete=parent.incomplete or config.incomplete,
            )
        options = _mapping(data.get("compilerOptions"))
        if isinstance(options.get("baseUrl"), str):
            config = replace(config, base_url=_Located(directory, options["baseUrl"]))
        if isinstance(options.get("paths"), dict):
            config = replace(config, paths=_Located(directory, options["paths"]))
        references = data.get("references")
        if isinstance(references, list):
            values = [_mapping(item).get("path") for item in references]
            found = [self._reference_path(directory, value) for value in values]
            config = replace(config, references=tuple(item for item in found if item))
        return config

    def _extended_path(self, directory: str, value: str) -> tuple[str | None, bool]:
        """The extended config, and whether a missing one is known to be external."""
        external = False
        if value.startswith("."):
            base = _join(directory, value)
        else:
            name, subpath = _split_package(value)
            packages = self._visible_packages(directory, name)
            external = not packages
            base = None
            if len(packages) == 1:
                base = _join(packages[0].directory, subpath or "tsconfig.json")
        if base is None:
            return None, external
        for path in (base, base + ".json", posixpath.join(base, "tsconfig.json")):
            if path in self._paths:
                return path, True
        return None, external

    def _reference_path(self, directory: str, value: object) -> str | None:
        base = _join(directory, value) if isinstance(value, str) else None
        if base is None:
            return None
        nested = posixpath.join(base, "tsconfig.json")
        return next((path for path in (base, nested) if path in self._paths), None)

    # Aliases

    def _resolve_alias(self, directory: str, specifier: str) -> Resolution | None:
        """Apply `paths` and `baseUrl`. None when neither names a file."""
        config = self._nearest_config(directory)
        if config is None:
            return None
        hit = self._probe_config(config, specifier)
        if hit is None:
            # A "solution" tsconfig only lists the projects that own the files.
            referenced = [self._config(path) for path in config.references]
            hits = {
                self._probe_config(item, specifier)
                for item in referenced
                if item is not config and _within(directory, item.directory)
            } - {None}
            if len(hits) > 1:
                return UNRESOLVED
            hit = hits.pop() if hits else None
        if hit is None:
            return None
        target, explicit = hit
        if explicit:
            return _internal(target)
        # A folder under baseUrl can share its name with an installed package, and
        # then the compiler and the runtime may disagree.
        name = _split_package(specifier)[0]
        workspace = self._resolve_workspace(directory, specifier)
        if workspace is not None:
            return workspace if workspace.targets == (target,) else UNRESOLVED
        if name in _NODE_BUILTINS or self._declared_versions(directory, name)[0]:
            return UNRESOLVED
        return _internal(target)

    def _probe_config(
        self, config: _TsConfig, specifier: str
    ) -> tuple[str, bool] | None:
        """The file, and whether a specific alias (not a catch-all) named it."""
        if config.paths is not None:
            match = _match_pattern(config.paths.value, specifier)
            if match is not None:
                for path in config.alias_targets(*match):
                    target = self._probe(path)
                    if target:
                        return target, match[0] != "*"
        base = config.base_directory()
        path = _join(base, specifier) if base is not None else None
        target = self._probe(path) if path else None
        return (target, False) if target else None

    # Packages

    @cached_property
    def _manifests(self) -> tuple[dict[str, dict[str, Any]], dict[str, list[str]]]:
        """Each package.json by directory, and the globs each workspace declares."""
        manifests: dict[str, dict[str, Any]] = {}
        workspaces: dict[str, list[str]] = {}
        for path in sorted(self._paths):
            directory, _, name = path.rpartition("/")
            if "node_modules" in directory.split("/"):
                continue
            globs: list[str] = []
            if name == "package.json":
                manifests[directory] = data = self._load_json(path) or {}
                value = data.get("workspaces")
                globs = _strings(_mapping(value).get("packages") or value)
            elif name == "lerna.json":
                globs = _strings((self._load_json(path) or {}).get("packages"))
            elif name == "pnpm-workspace.yaml":
                globs = self._pnpm_globs(path)
            elif name == "rush.json":
                projects = (self._load_json(path) or {}).get("projects")
                if isinstance(projects, list):
                    folders = [_mapping(item).get("projectFolder") for item in projects]
                    globs = _strings(folders)
            if globs:
                workspaces.setdefault(directory, []).extend(globs)
        return manifests, workspaces

    @cached_property
    def _workspace_roots(self) -> dict[str, list[str]]:
        """Package directory -> the workspaces that include it."""
        manifests, workspaces = self._manifests
        roots: dict[str, list[str]] = {}
        for root, globs in workspaces.items():
            wanted = [_workspace_glob(glob) for glob in globs if glob[:1] != "!"]
            unwanted = [_workspace_glob(glob[1:]) for glob in globs if glob[:1] == "!"]
            for directory in manifests:
                if not _within(directory, root):
                    continue
                relative = directory[len(root) :].strip("/") + "/"
                included = directory == root or (
                    any(glob and glob.fullmatch(relative) for glob in wanted)
                    and not any(glob and glob.fullmatch(relative) for glob in unwanted)
                )
                if included:
                    roots.setdefault(directory, []).append(root)
        return roots

    @cached_property
    def _packages(self) -> dict[str, list[_Package]]:
        """Every named package in the tree, workspace member or not."""
        roots = self._workspace_roots
        packages: dict[str, list[_Package]] = {}
        for directory, manifest in self._manifests[0].items():
            name = manifest.get("name")
            if isinstance(name, str):
                package = _Package(directory, manifest, tuple(roots.get(directory, ())))
                packages.setdefault(name, []).append(package)
        return packages

    def _pnpm_globs(self, path: str) -> list[str]:
        try:
            data = yaml.safe_load(self._read(path))
        except (yaml.YAMLError, UnicodeDecodeError):
            return []
        return _strings(_mapping(data).get("packages"))

    def _visible_packages(self, directory: str, name: str) -> list[_Package]:
        """Workspace packages called ``name`` that code in ``directory`` can reach."""
        return [
            package
            for package in self._packages.get(name, ())
            if any(_within(directory, root) for root in package.roots)
        ]

    def _scope(self, directory: str) -> _Package | None:
        """The package that owns ``directory``."""
        for parent in _ancestors(directory):
            path = posixpath.join(parent, "package.json")
            if path in self._paths:
                return _Package(parent, self._load_json(path) or {})
        return None

    def _declared_versions(self, directory: str, name: str) -> tuple[list[str], str]:
        """Ranges the closest declaring package.json asks for, and its directory."""
        for parent in _ancestors(directory):
            path = posixpath.join(parent, "package.json")
            if path not in self._paths:
                continue
            manifest = self._load_json(path) or {}
            fields = [_mapping(manifest.get(field)) for field in _DEPENDENCY_FIELDS]
            versions = _strings([field.get(name) for field in fields])
            if versions:
                return versions, parent
        return [], ""

    def _resolve_workspace(self, directory: str, specifier: str) -> Resolution | None:
        name, subpath = _split_package(specifier)
        packages = self._visible_packages(directory, name)
        if len(packages) > 1:
            return UNRESOLVED
        if packages:
            package = packages[0]
            versions, declared_in = self._declared_versions(directory, name)
            from_member = declared_in in self._workspace_roots
            version = package.manifest.get("version")
            if versions and not any(
                _is_workspace_link(wanted, version, from_member) for wanted in versions
            ):
                return UNRESOLVED
        else:
            # Node lets a package import itself by name once it has `exports`.
            scope = self._scope(directory)
            if (
                scope is None
                or scope.manifest.get("name") != name
                or "exports" not in scope.manifest
            ):
                return None
            package = scope
        if not subpath:
            return _internal(self._entry(package) or package.manifest_path)
        target = self._subpath(package, subpath)
        return _internal(target) if target else UNRESOLVED

    def _entry(self, package: _Package) -> str | None:
        manifest = package.manifest
        targets = _export_targets(manifest.get("exports"), ".")
        fields = ("source", "module", "main", "types", "typings")
        targets += _strings([manifest.get(field) for field in fields])
        for target in targets:
            found = self._package_file(package, target)
            if found:
                return found
        return self._probe_index(package.directory)

    def _subpath(self, package: _Package, subpath: str) -> str | None:
        for target in _export_targets(package.manifest.get("exports"), "./" + subpath):
            found = self._package_file(package, target)
            if found:
                return found
        path = _join(package.directory, subpath)
        if path is None or not _within(path, package.directory):
            return None
        return self._probe(path) or self._package_file(package, subpath)

    def _package_file(self, package: _Package, target: str) -> str | None:
        """The file a manifest names, or the source it is conventionally built from."""
        path = _join(package.directory, target)
        if path is None or not _within(path, package.directory):
            return None
        found = self._probe_file(path) or self._probe_index(path)
        if found:
            return found
        first, *rest = path[len(package.directory) :].strip("/").split("/")
        if first not in _BUILT_DIRECTORIES or not rest:
            return None
        layouts = [rest]
        if rest[0] in _BUILT_FORMATS and len(rest) > 1:
            layouts.append(rest[1:])
        for root in ("src", ""):
            for layout in layouts:
                stem = _BUILT_EXTENSION.sub("", "/".join(layout))
                source = posixpath.join(package.directory, root, stem)
                found = self._probe_file(source) or self._probe_index(source)
                if found:
                    return found
        return None

    def _resolve_package_import(self, directory: str, specifier: str) -> Resolution:
        """package.json `imports`, whose names start with ``#``."""
        scope = self._scope(directory)
        if scope is None:
            return UNRESOLVED
        for target in _export_targets(scope.manifest.get("imports"), specifier):
            if target.startswith("./"):
                found = self._package_file(scope, target)
                if found:
                    return _internal(found)
        return UNRESOLVED

    def _classify_unknown(self, directory: str, specifier: str) -> Resolution:
        """No file was found. Call it external only without signs of a local alias."""
        name = _split_package(specifier)[0]
        if not _PACKAGE_NAME.fullmatch(name):
            return UNRESOLVED
        versions, _ = self._declared_versions(directory, name)
        if versions:
            local = any(item.startswith(_LOCAL_PROTOCOLS) for item in versions)
            return UNRESOLVED if local else EXTERNAL
        if name in self._packages or self._looks_aliased(directory, specifier):
            return UNRESOLVED
        return EXTERNAL

    def _looks_aliased(self, directory: str, specifier: str) -> bool:
        config = self._nearest_config(directory)
        if config is not None:
            if config.incomplete:
                return True
            projects = [config, *(self._config(path) for path in config.references)]
            if any(self._misses_alias(item, specifier) for item in projects):
                return True
        for parent in _ancestors(directory):
            # Aliases that the nearest config does not inherit, but a build tool may.
            for name in (*_CONFIG_FILES, "tsconfig.base.json"):
                path = posixpath.join(parent, name)
                if path in self._paths and self._probe_config(
                    self._config(path), specifier
                ):
                    return True
            if self._probe(posixpath.join(parent, specifier)):
                return True
        return False

    def _misses_alias(self, config: _TsConfig, specifier: str) -> bool:
        """Whether a specific alias covers the name but its file is absent."""
        if config.paths is None:
            return False
        match = _match_pattern(config.paths.value, specifier)
        if match is None or match[0] == "*":
            return False
        targets = config.alias_targets(*match)
        installed = ["node_modules" in path.split("/") for path in targets]
        return not all(installed) or not targets


class JavaScriptAdapter:
    name = "javascript"
    extensions = frozenset(
        {".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx", ".mts", ".cts"}
    )
    config_names = frozenset(
        {
            "tsconfig.json",
            "jsconfig.json",
            "package.json",
            "tsconfig.base.json",
            "tsconfig.build.json",
            "tsconfig.app.json",
            "tsconfig.lib.json",
            "tsconfig.node.json",
            "tsconfig.paths.json",
            "pnpm-workspace.yaml",
            "lerna.json",
            "rush.json",
        }
    )

    def extract(self, extension: str, source: bytes) -> FileFacts:
        return _extract(extension, source)

    def resolver(self, context: ResolverContext) -> _JavaScriptResolver:
        return _JavaScriptResolver(context)


ADAPTER = JavaScriptAdapter()
