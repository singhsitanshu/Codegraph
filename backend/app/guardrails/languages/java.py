"""Java imports: extraction, and resolution by declared package.

Edges found here can block a merge, so anything that is not certain stays
``UNRESOLVED``: a missing edge costs far less than a wrong one.
"""

from __future__ import annotations

import posixpath
import re
from collections import defaultdict
from collections.abc import Iterator
from functools import lru_cache

import tree_sitter_java
from tree_sitter import Language, Node, Parser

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

STATIC = "static"  # RawImport.names of a static import; the specifier is the bare name

_GENERATED = re.compile(rb"(?<![\w-])@generated\b|Code generated|DO NOT EDIT")
_COMMENTS = {"line_comment", "block_comment"}
_TYPES = {
    "class_declaration",
    "interface_declaration",
    "enum_declaration",
    "record_declaration",
    "annotation_type_declaration",
}
# Strings are matched too, so that "/*" inside one does not open a comment.
_COMMENT_OR_STRING = re.compile(
    r'"""(?:\\.|[^\\])*?"""'
    r'|"(?:\\.|[^"\\\n])*"'
    r"|'(?:\\.|[^'\\\n])*'"
    r"|//[^\n]*|/\*.*?\*/",
    re.DOTALL,
)
_IDENTIFIER = re.compile(r"[\w$]+")
_QUALIFIED_NAME = re.compile(r"[^\W\d][\w$]*(?:\.[^\W\d][\w$]*)*")


# --- Extraction -------------------------------------------------------------


@lru_cache(maxsize=None)
def _parser() -> Parser:
    return Parser(Language(tree_sitter_java.language()))


def _name(node: Node) -> str | None:
    """The dotted name in a package or import declaration."""
    for child in node.named_children:
        if child.type == "ERROR":
            return None
        if child.type in {"identifier", "scoped_identifier"}:
            if child.has_error:  # e.g. `import module java.base`
                return None
            text = (child.text or b"").decode("utf-8", "replace")
            name = "".join(_COMMENT_OR_STRING.sub("", text).split())
            return name if _QUALIFIED_NAME.fullmatch(name) else None
    return None


def _top_level(root: Node) -> Iterator[Node]:
    """Children of the file, looking through the error nodes of broken syntax."""
    for node in root.children:
        if node.type == "ERROR":
            yield from node.children
        else:
            yield node


def _has_generated_annotation(declaration: Node) -> bool:
    for modifiers in declaration.children:
        if modifiers.type != "modifiers":
            continue
        for annotation in modifiers.children:
            # Without arguments it is a coverage marker on hand-written code.
            if annotation.type == "annotation":
                name = annotation.child_by_field_name("name")
                text = (name.text or b"") if name is not None else b""
                if text.split(b".")[-1] == b"Generated":
                    return True
    return False


def _import(node: Node, used: set[str]) -> RawImport | None:
    name = _name(node)
    if name is None:
        return None
    is_static = any(child.type == "static" for child in node.children)
    is_wildcard = any(child.type == "asterisk" for child in node.children)
    kind = ImportKind.RUNTIME
    if not is_static and not is_wildcard and name.split(".")[-1] not in used:
        kind = ImportKind.TYPE_ONLY  # only Javadoc can be using it
    return RawImport(
        specifier=name + ".*" if is_wildcard else name,
        line=node.start_point[0] + 1,
        statement=" ".join((node.text or b"").decode("utf-8", "replace").split()),
        names=(STATIC,) if is_static else (),
        kind=kind,
    )


def _extract(source: bytes) -> FileFacts:
    root = _parser().parse(source).root_node
    package: str | None = None
    declarations: list[Node] = []
    generated = False
    leading = True
    for node in _top_level(root):
        if node.type in _COMMENTS:
            generated |= leading and bool(_GENERATED.search(node.text or b""))
            continue
        leading = False
        if node.type == "package_declaration":
            package = package or _name(node)
        elif node.type == "import_declaration":
            declarations.append(node)
        elif node.type in _TYPES:
            generated |= _has_generated_annotation(node)

    imports: list[RawImport] = []
    if declarations:
        # Blank out the imports themselves so that they do not count as uses.
        code = bytearray(source)
        for node in declarations:
            code[node.start_byte : node.end_byte] = b" " * (
                node.end_byte - node.start_byte
            )
        text = _COMMENT_OR_STRING.sub(" ", code.decode("utf-8", "replace"))
        used = set(_IDENTIFIER.findall(text))
        imports = [raw for node in declarations if (raw := _import(node, used))]
    return FileFacts(imports=tuple(imports), package=package, generated=generated)


# --- Resolution -------------------------------------------------------------

_JVM_EXTENSIONS = (".kt", ".scala", ".groovy")
_SOURCE_SET = re.compile(r"(?:^|/)src/([^/]+)/(?:java|kotlin|scala|groovy)(?:/|$)")
_TEST_SEGMENT = re.compile(r"tests?|testdata|testsrc|javatests|fixtures", re.IGNORECASE)


def _source_root(path: str, package: str | None) -> str:
    """The directory that packages start from, e.g. ``core/src/main/java``."""
    directory = posixpath.dirname(path)
    suffix = (package or "").replace(".", "/")
    if suffix and ("/" + directory).endswith("/" + suffix):
        return directory[: len(directory) - len(suffix)].rstrip("/")
    return directory


def _module(root: str) -> str:
    """The Gradle or Maven module that owns a source root."""
    head, found, _ = ("/" + root + "/").rpartition("/src/")
    return head.strip("/") if found else root


def _is_test_root(root: str) -> bool:
    source_set = _SOURCE_SET.search(root)
    if source_set:  # the module itself may be called spring-boot-test
        return "test" in source_set[1].lower()
    return any(_TEST_SEGMENT.fullmatch(segment) for segment in root.split("/"))


def _prefixes(name: str) -> Iterator[str]:
    """``a.b.C`` -> ``a.b.C``, ``a.b``, ``a``."""
    while name:
        yield name
        name = name.rpartition(".")[0]


class _JavaResolver:
    def __init__(self, context: ResolverContext) -> None:
        self._classes: dict[str, list[str]] = defaultdict(list)
        self._packages: dict[str, set[str]] = defaultdict(set)  # name -> directories
        self._roots: dict[str, str] = {}
        self._test_roots: dict[str, bool] = {}
        self._memo: dict[tuple[str, str, bool], Resolution] = {}
        jvm_directories: set[str] = set()
        for path in sorted(context.paths):
            directory, _, name = path.rpartition("/")
            if name.endswith(_JVM_EXTENSIONS):
                jvm_directories.add(directory)
            elif name.endswith(".java"):
                package = context.facts(path).package
                self._roots[path] = _source_root(path, package)
                if package:
                    self._packages[package].add(directory)
                    self._classes[f"{package}.{name[:-5]}"].append(path)
        self._add_jvm_packages(jvm_directories)

    def _add_jvm_packages(self, directories: set[str]) -> None:
        """Note packages of languages we do not parse, so their classes are not lost.

        Without a conventional source root every suffix of the directory might be
        the package. Too many candidates only make a result unresolved.
        """
        for directory in directories:
            match = _SOURCE_SET.search(directory)
            relative = directory[match.end() :] if match else directory
            parts = relative.split("/") if relative else []
            for start in range(1 if match else len(parts)):
                package = ".".join(parts[start:])
                if package and not package.startswith("java."):
                    self._packages[package].add(directory)

    def resolve(self, source_path: str, raw: RawImport) -> Resolution:
        root = self._roots.get(source_path)
        if root is None:
            root = self._roots[source_path] = _source_root(source_path, None)
        key = root, raw.specifier, STATIC in raw.names
        result = self._memo.get(key)
        if result is None:
            result = self._memo[key] = self._resolve(*key)
        return result

    def _resolve(self, root: str, specifier: str, is_static: bool) -> Resolution:
        is_wildcard = specifier.endswith(".*")
        name = specifier.removesuffix(".*")
        if is_static and not is_wildcard:
            name = name.rpartition(".")[0]  # drop the imported member
        for prefix in _prefixes(name):
            if prefix in self._classes and prefix in self._packages and prefix != name:
                return UNRESOLVED
            if prefix in self._classes:
                return self._choose(root, prefix)
            if prefix in self._packages:
                if prefix == name and is_wildcard and not is_static:
                    return self._package_directory(prefix)
                # Generated, Kotlin or second-in-file classes are not indexed.
                return UNRESOLVED
        return EXTERNAL

    def _choose(self, root: str, name: str) -> Resolution:
        """Pick the class visible from ``root``; copies elsewhere are ambiguous."""
        candidates = self._classes[name]
        if not self._is_test(root):
            candidates = [p for p in candidates if not self._is_test(self._roots[p])]
        same_root = [path for path in candidates if self._roots[path] == root]
        if name.startswith("java."):  # a stub elsewhere does not replace the JDK
            candidates = same_root
        module = _module(root)
        same_module = [p for p in candidates if _module(self._roots[p]) == module]
        for group in (same_root, same_module, candidates):
            if group:
                if len(group) == 1:
                    return Resolution(ResolutionStatus.INTERNAL, (group[0],))
                return UNRESOLVED
        return UNRESOLVED

    def _package_directory(self, package: str) -> Resolution:
        """The one main directory of a package; classes may come from any of several."""
        suffix = "/" + package.replace(".", "/")
        directories = [
            directory
            for directory in self._packages[package]
            if not self._is_test(("/" + directory).removesuffix(suffix).strip("/"))
        ]
        if len(directories) != 1 or not directories[0] or package.startswith("java."):
            return UNRESOLVED
        return Resolution(ResolutionStatus.INTERNAL, (directories[0],))

    def _is_test(self, root: str) -> bool:
        if root not in self._test_roots:
            self._test_roots[root] = _is_test_root(root)
        return self._test_roots[root]


class JavaAdapter:
    name = "java"
    extensions = frozenset({".java"})
    config_names: frozenset[str] = frozenset()

    def extract(self, extension: str, source: bytes) -> FileFacts:
        return _extract(source)

    def resolver(self, context: ResolverContext) -> _JavaResolver:
        return _JavaResolver(context)


ADAPTER = JavaAdapter()
