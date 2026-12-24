"""Go import extraction and resolution.

An internal target is the package directory (``"."`` for the repository root).
Imports resolve through every ``go.mod`` in the tree, longest module path first,
honouring ``replace`` directives that point at a local directory.
"""

from __future__ import annotations

import posixpath
import re
import threading

import tree_sitter_go
from tree_sitter import Language, Node, Parser

from app.guardrails.model import (
    FileFacts,
    RawImport,
    Resolution,
    ResolutionStatus,
    ResolverContext,
)

_GENERATED = re.compile(r"^// Code generated .* DO NOT EDIT\.$", re.MULTILINE)

_local = threading.local()


def _parser() -> Parser:
    parser = getattr(_local, "parser", None)
    if parser is None:
        parser = _local.parser = Parser(Language(tree_sitter_go.language()))
    return parser


def _text(node: Node) -> str:
    return (node.text or b"").decode("utf-8", errors="replace")


def _literal(node: Node) -> str | None:
    """Value of an import path literal; None when it needs escape handling."""
    raw = _text(node)
    if len(raw) < 2 or raw[0] != raw[-1] or raw[0] not in '"`':
        return None
    value = raw[1:-1]
    return None if raw[0] == '"' and "\\" in value else value


def _spec(node: Node) -> RawImport | None:
    path = node.child_by_field_name("path")
    if path is None or node.has_error:
        return None
    value = _literal(path)
    if not value:
        return None
    alias = node.child_by_field_name("name")
    names = (_text(alias),) if alias is not None else ()
    statement = " ".join(_text(node).split())
    return RawImport(value, node.start_point.row + 1, f"import {statement}", names)


def _extract(source: bytes) -> FileFacts:
    root = _parser().parse(source).root_node
    imports: list[RawImport] = []
    package: str | None = None
    header_end = len(source)
    for child in root.children:
        if child.type == "package_clause":
            header_end = child.start_byte
            ident = next((c for c in child.children if c.type == "package_identifier"), None)
            package = _text(ident) if ident is not None else None
        elif child.type == "import_declaration":
            stack = [child]
            while stack:
                node = stack.pop()
                if node.type == "import_spec":
                    if (found := _spec(node)) is not None:
                        imports.append(found)
                else:
                    stack.extend(node.children)
    imports.sort(key=lambda i: i.line)
    header = source[:header_end].decode("utf-8", errors="replace")
    return FileFacts(
        imports=tuple(imports), package=package, generated=bool(_GENERATED.search(header))
    )


# --- resolution -----------------------------------------------------------------

_UNRESOLVED = Resolution(ResolutionStatus.UNRESOLVED)
_EXTERNAL = Resolution(ResolutionStatus.EXTERNAL)


def _unquote(token: str) -> str:
    return token.strip().strip('"`')


def _parse_go_mod(directory: str, text: str) -> list[tuple[str, str]]:
    """(module path, repo directory) pairs: the module itself and local replaces."""
    pairs: list[tuple[str, str]] = []
    in_replace = False
    for raw in text.splitlines():
        line = raw.split("//", 1)[0].strip()
        if not line:
            continue
        if in_replace:
            if line.startswith(")"):
                in_replace = False
                continue
            spec = line
        elif line.startswith("module"):
            tokens = line.split()
            if len(tokens) >= 2 and tokens[0] == "module":
                pairs.append((_unquote(tokens[1]), directory))
            continue
        elif line.startswith("replace"):
            rest = line[len("replace"):].strip()
            if rest.startswith("("):
                in_replace = True
                continue
            spec = rest
        else:
            continue
        old, arrow, new = spec.partition("=>")
        if not arrow or not old.split() or not new.split():
            continue
        target = _unquote(new.split()[0])
        if not target.startswith(("./", "../")) and target not in (".", ".."):
            continue
        resolved = posixpath.normpath(posixpath.join(directory or ".", target))
        if resolved == ".." or resolved.startswith("../"):
            continue  # outside the repository
        pairs.append((_unquote(old.split()[0]), "" if resolved == "." else resolved))
    return pairs


class _GoResolver:
    def __init__(self, context: ResolverContext) -> None:
        modules: dict[str, str] = {}
        ambiguous: set[str] = set()
        gomod_dirs: set[str] = set()
        go_dirs: set[str] = set()
        for path in context.paths:
            base = posixpath.basename(path)
            directory = posixpath.dirname(path)
            if base == "go.mod":
                gomod_dirs.add(directory)
            elif base.endswith(".go") and not base.endswith("_test.go"):
                go_dirs.add(directory)
        for directory in gomod_dirs:
            try:
                text = context.read(_join(directory, "go.mod")).decode("utf-8", errors="replace")
            except (KeyError, OSError):
                continue
            for module, target in _parse_go_mod(directory, text):
                if modules.setdefault(module, target) != target:
                    ambiguous.add(module)
        self._modules = modules
        self._ambiguous = ambiguous
        self._gomod_dirs = gomod_dirs
        self._go_dirs = go_dirs

    def resolve(self, source_path: str, raw: RawImport) -> Resolution:
        path = raw.specifier
        if path == "C":
            return _EXTERNAL
        prefix = path
        while True:
            if prefix in self._modules:
                break
            prefix, slash, _ = prefix.rpartition("/")
            if not slash:
                return _EXTERNAL
        if prefix in self._ambiguous:
            return _UNRESOLVED
        base = self._modules[prefix]
        rest = path[len(prefix) + 1:]
        directory = _join(base, rest)
        # A nested go.mod makes the subtree another module, not part of this one.
        cut = directory
        while len(cut) > len(base):
            if cut in self._gomod_dirs and cut != base:
                return _UNRESOLVED
            cut = posixpath.dirname(cut)
        if directory not in self._go_dirs:
            return _UNRESOLVED
        return Resolution(ResolutionStatus.INTERNAL, (directory or ".",))


def _join(directory: str, name: str) -> str:
    return f"{directory}/{name}" if directory and name else directory or name


class GoAdapter:
    name = "go"
    extensions = frozenset({".go"})
    config_names = frozenset({"go.mod"})

    def extract(self, extension: str, source: bytes) -> FileFacts:
        return _extract(source)

    def resolver(self, context: ResolverContext) -> _GoResolver:
        return _GoResolver(context)


ADAPTER = GoAdapter()
