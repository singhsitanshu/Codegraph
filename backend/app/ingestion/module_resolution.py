"""Find the repository files that an import refers to.

Only paths of ingested files are known: no manifests, no installed packages.
An import that fits no file, or more than one, resolves to nothing.
"""

import posixpath
import re
import sys
from collections.abc import Iterable, Iterator
from dataclasses import dataclass


# ``test`` is excluded because repositories use it for their own tests.
_PYTHON_STDLIB = frozenset(sys.stdlib_module_names) - {"test"}
_PYTHON_SOURCE_DIRECTORIES = ("src", "lib", "python")

_JAVASCRIPT_EXTENSIONS = (".ts", ".tsx", ".js", ".jsx")
# TypeScript sources are imported by the name of their compiled output.
_COMPILED_FROM = {".js": (".ts", ".tsx"), ".jsx": (".tsx",)}
_JAVASCRIPT_ALIASES = ("@/", "~/")
_JAVASCRIPT_SOURCE_DIRECTORIES = ("src", "app")

_GO_STDLIB = frozenset(
    "archive bufio builtin bytes cmp compress container context crypto database debug embed "
    "encoding errors expvar flag fmt go hash html image index io iter log maps math mime net os "
    "path plugin reflect regexp runtime slices sort strconv strings structs sync syscall testing "
    "text time unicode unique unsafe weak".split()
)
# On these hosts the first three segments name a repository, never a directory.
_GO_REPOSITORY_HOSTS = ("github.com/", "gitlab.com/", "bitbucket.org/", "golang.org/x/")


def _join(directory: str, name: str) -> str:
    return f"{directory}/{name}" if directory else name


def _ancestors(directory: str) -> Iterator[str]:
    """Yield ``directory`` and everything above it, nearest first."""

    while directory:
        yield directory
        directory = posixpath.dirname(directory)
    yield ""


@dataclass(frozen=True, slots=True)
class PythonModule:
    """A module file, a package directory, or a package with its ``__init__``."""

    file: str | None
    directory: str | None


class PythonModules:
    """Resolve Python module names against the repository's files."""

    def __init__(self, paths: Iterable[str]) -> None:
        self._files = {path for path in paths if path.endswith(".py")}
        self._directories: set[str] = set()
        for path in self._files:
            self._directories.update(_ancestors(posixpath.dirname(path)))
        self._found: dict[tuple[str, str, int], PythonModule | None] = {}

    def find(self, importer: str, module: str, level: int) -> PythonModule | None:
        """Return what ``module`` names for ``importer``, if exactly one thing."""

        key = (posixpath.dirname(importer), module, level)
        if key not in self._found:
            self._found[key] = self._find(*key)
        return self._found[key]

    def submodule(self, package: PythonModule, name: str) -> PythonModule | None:
        """Return the module ``name`` inside ``package``."""

        return None if package.directory is None else self._locate(package.directory, [name])

    def _find(self, directory: str, module: str, level: int) -> PythonModule | None:
        parts = module.split(".") if module else []
        if level:
            for _ in range(level - 1):
                if not directory:
                    return None
                directory = posixpath.dirname(directory)
            return self._locate(directory, parts)
        if not parts or parts[0] in _PYTHON_STDLIB:
            return None
        found = {
            located
            for root in self._import_roots(directory)
            if (located := self._locate(root, parts)) is not None
        }
        # Python takes a directory without an ``__init__`` only when nothing else fits.
        found = {located for located in found if located.file is not None} or found
        return found.pop() if len(found) == 1 else None

    def _import_roots(self, directory: str) -> Iterator[str]:
        """Yield the directories that may be on ``sys.path`` for an importer.

        A directory with an ``__init__`` is a package: its files are imported
        through it, so ``import redis`` beside ``redis.py`` means another module.
        """

        for ancestor in _ancestors(directory):
            for root in (ancestor, *(_join(ancestor, d) for d in _PYTHON_SOURCE_DIRECTORIES)):
                if root in self._directories and _join(root, "__init__.py") not in self._files:
                    yield root

    def _locate(self, directory: str, parts: list[str]) -> PythonModule | None:
        path = directory
        for index, part in enumerate(parts):
            path = _join(path, part)
            if path not in self._directories:
                file = f"{path}.py"
                last = index == len(parts) - 1
                return PythonModule(file, None) if last and file in self._files else None
        if path not in self._directories:
            return None
        init = _join(path, "__init__.py")
        return PythonModule(init if init in self._files else None, path)


class JavaScriptModules:
    """Resolve JavaScript and TypeScript specifiers against the repository's files."""

    def __init__(self, paths: Iterable[str]) -> None:
        self._files = {path for path in paths if path.endswith(_JAVASCRIPT_EXTENSIONS)}
        self._found: dict[tuple[str, str], str | None] = {}

    def find(self, importer: str, specifier: str) -> str | None:
        """Return the one file ``specifier`` names; package names are external."""

        key = (posixpath.dirname(importer), specifier)
        if key not in self._found:
            self._found[key] = self._find(*key)
        return self._found[key]

    def _find(self, directory: str, specifier: str) -> str | None:
        specifier = specifier.partition("?")[0]
        if specifier.split("/")[0] in (".", ".."):
            path = posixpath.normpath(_join(directory, specifier))
            if path.split("/")[0] == "..":
                return None
            return self._probe("" if path == "." else path, specifier.endswith(("/", ".")))
        if not specifier.startswith(_JAVASCRIPT_ALIASES):
            return None
        tail = posixpath.normpath(specifier[2:])
        found = {
            file
            for ancestor in _ancestors(directory)
            for root in (ancestor, *(_join(ancestor, d) for d in _JAVASCRIPT_SOURCE_DIRECTORIES))
            if (file := self._probe(_join(root, tail), False)) is not None
        }
        return found.pop() if len(found) == 1 else None

    def _probe(self, path: str, only_directory: bool) -> str | None:
        if not only_directory:
            if path in self._files:
                return path
            stem, extension = posixpath.splitext(path)
            candidates = [path + suffix for suffix in _JAVASCRIPT_EXTENSIONS]
            candidates += [stem + suffix for suffix in _COMPILED_FROM.get(extension, ())]
            found = [candidate for candidate in candidates if candidate in self._files]
            if found:
                return found[0] if len(found) == 1 else None
        index = _join(path, "index")
        found = [
            index + suffix for suffix in _JAVASCRIPT_EXTENSIONS if index + suffix in self._files
        ]
        return found[0] if len(found) == 1 else None


class GoPackages:
    """Resolve Go import paths to package directories.

    An import path that contains the ``owner/name`` of the repository names the
    directory after it. The module path in ``go.mod`` is not known, so any other
    path is matched by its longest suffix that is also the end of a directory.
    """

    def __init__(self, paths: Iterable[str], repository: str) -> None:
        self._own_path = re.compile(
            rf"[^/]+/{re.escape(repository)}(?:/v[0-9]+)?(?:/(.+))?", re.IGNORECASE
        )
        self._directories = {posixpath.dirname(path) for path in paths if path.endswith(".go")}
        self._by_suffix: dict[str, set[str]] = {}
        for directory in self._directories:
            parts = directory.split("/") if directory else []
            for start in range(len(parts)):
                self._by_suffix.setdefault("/".join(parts[start:]), set()).add(directory)
        self._found: dict[str, str | None] = {}

    def find(self, import_path: str) -> str | None:
        """Return the directory ``import_path`` names, if exactly one fits."""

        if import_path not in self._found:
            self._found[import_path] = self._find(import_path)
        return self._found[import_path]

    def _find(self, import_path: str) -> str | None:
        own = self._own_path.fullmatch(import_path)
        if own is not None and (own[1] or "") in self._directories:
            return own[1] or ""
        parts = import_path.split("/")
        if parts[0] in _GO_STDLIB:
            return None
        prefix = 3 if import_path.startswith(_GO_REPOSITORY_HOSTS) else 1
        if prefix == 1 and "." in parts[0]:
            prefix = 2  # a host alone is not a module path
        for start in range(prefix, len(parts)):
            directories = self._by_suffix.get("/".join(parts[start:]))
            if directories:
                return next(iter(directories)) if len(directories) == 1 else None
        return None
