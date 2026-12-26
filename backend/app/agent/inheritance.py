"""Find the class that provides an inherited member, if the source proves it.

This applies the rules ingestion resolves calls by, to the few files that can
matter: those defining a class named in the chain of bases, and those the
imports between them lead through.
"""

from collections.abc import Iterator, Mapping
from dataclasses import dataclass, replace

from app.agent import code_queries
from app.agent.search_text import TEST_PATHS
from app.ingestion.call_resolution import CallResolver
from app.parsing.parse_results import CallSite
from app.parsing.symbols.records import (
    FileSymbols,
    FunctionSymbol,
    Scope,
    ScopeKind,
    decode_symbols,
)


MAX_FILE_PATHS = 20_000
MAX_LOADED_FILES = 60
MAX_FILES_PER_CLASS = 10
MAX_ROUNDS = 8

_FAMILIES = {
    ".py": "python",
    ".js": "javascript",
    ".jsx": "javascript",
    ".ts": "javascript",
    ".tsx": "javascript",
}


@dataclass(frozen=True, slots=True)
class ClassMember:
    """A member as its class defines it."""

    file_path: str
    qualified_name: str


def class_names(symbols: FileSymbols) -> dict[int, str]:
    """Return the qualified name of every class of a file, by scope index."""

    names: dict[int, str] = {}
    for index, scope in enumerate(symbols.scopes):
        if scope.kind is ScopeKind.MODULE:
            continue
        outer = names.get(scope.parent or 0, "")
        names[index] = f"{outer}.{scope.name}" if outer else scope.name
    return {
        index: name
        for index, name in names.items()
        if symbols.scopes[index].kind is ScopeKind.CLASS
    }


class _KnownFiles(Mapping[str, FileSymbols]):
    """All paths of a repository, with symbols only for the files loaded so far.

    ``missing`` collects the other files whose symbols were needed.
    """

    def __init__(self, paths: list[str], loaded: dict[str, FileSymbols]) -> None:
        self._paths = dict.fromkeys(paths)
        self._loaded = loaded
        self.missing: set[str] = set()

    def __getitem__(self, path: str) -> FileSymbols:
        if path in self._loaded:
            return self._loaded[path]
        if path not in self._paths:
            raise KeyError(path)
        self.missing.add(path)
        return self._placeholder(path)

    def __iter__(self) -> Iterator[str]:
        return iter(self._paths)

    def __len__(self) -> int:
        return len(self._paths)

    def items(self) -> list[tuple[str, FileSymbols]]:
        """Return every file, without counting the others as needed."""

        return [
            (path, self._loaded.get(path) or self._placeholder(path)) for path in self._paths
        ]

    @staticmethod
    def _placeholder(path: str) -> FileSymbols:
        return FileSymbols(family=_FAMILIES.get(path[path.rfind(".") :], ""))


def _mark_member(symbols: FileSymbols, member: str) -> FileSymbols:
    """Make ``member`` a method wherever a class has it, numbered by its scope.

    The resolver answers calls, so this lets it find attributes as well.
    """

    def mark(index: int, scope: Scope) -> Scope:
        if scope.kind is not ScopeKind.CLASS:
            return scope
        bindings = tuple(item for item in scope.bindings if item.name != member)
        functions = tuple(item for item in scope.functions if item.name != member)
        if len(bindings) == len(scope.bindings) and len(functions) == len(scope.functions):
            return scope
        return replace(
            scope,
            bindings=bindings,
            functions=(*functions, FunctionSymbol(member, line=index, column=0)),
        )

    return replace(
        symbols, scopes=tuple(mark(index, scope) for index, scope in enumerate(symbols.scopes))
    )


def _find_owner(
    files: _KnownFiles, loaded: dict[str, FileSymbols], start: tuple[str, str], member: str
) -> ClassMember | None:
    """Resolve ``member`` on an instance of the class ``start`` in its file."""

    file_path, class_name = start
    owners = {
        f"{path}\0{index}": ClassMember(path, f"{name}.{member}")
        for path, symbols in loaded.items()
        for index, name in class_names(symbols).items()
    }
    definitions = [
        {
            "file_path": path,
            "start_line": index,
            "start_column": 0,
            "entity_id": f"{path}\0{index}",
        }
        for path, symbols in loaded.items()
        for index in class_names(symbols)
    ]
    # The repository's name only matters for calls between Go modules.
    resolver = CallResolver(files, definitions, repository="")
    call = CallSite(
        name=member, syntax="", start_line=0, end_line=0, start_column=0, end_column=0,
        receiver=f"{class_name}{{}}",
    )
    found, _ = resolver.resolve(file_path, call)
    return owners.get(found[0]) if len(found) == 1 else None


def _next_classes(loaded: dict[str, FileSymbols], names: set[str]) -> set[str]:
    """Return the base classes of the classes called ``names``, by simple name."""

    bases = set()
    for symbols in loaded.values():
        imported = {
            binding.name: binding.source.name
            for binding in symbols.scopes[0].bindings
            if binding.source is not None and binding.source.name
        }
        for scope in symbols.scopes:
            if scope.kind is ScopeKind.CLASS and scope.name in names:
                for base in scope.bases:
                    name = base.rpartition(".")[2]
                    bases.add(imported.get(name, name))
    return bases


async def find_inherited_member(
    repo_name: str, start: tuple[str, str], member: str
) -> ClassMember | None:
    """Return where the class ``start`` gets ``member`` from.

    ``start`` is a file path and the qualified name of a class in it. The answer
    is ``None`` when an unknown or ambiguous base could provide the member.
    """

    paths = await code_queries.fetch_limited_file_paths(repo_name, MAX_FILE_PATHS + 1)
    if len(paths) > MAX_FILE_PATHS:
        return None
    loaded: dict[str, FileSymbols] = {}
    wanted_files, wanted_classes = {start[0]}, {start[1].rpartition(".")[2]}
    known_classes = set(wanted_classes)
    for _ in range(MAX_ROUNDS):
        records = []
        if wanted_files:
            records += await code_queries.fetch_symbols_of_files(repo_name, sorted(wanted_files))
        if wanted_classes:
            by_class = await code_queries.fetch_class_files(
                repo_name, sorted(wanted_classes), None, TEST_PATHS, MAX_FILES_PER_CLASS + 1
            )
            found = [record["wanted"] for record in by_class]
            if any(found.count(name) > MAX_FILES_PER_CLASS for name in wanted_classes):
                return None
            records += by_class
        for record in records:
            symbols = decode_symbols(record["symbols"])
            if symbols is None:
                return None
            loaded[record["file_path"]] = _mark_member(symbols, member)
        if len(loaded) > MAX_LOADED_FILES:
            return None

        files = _KnownFiles(paths, loaded)
        owner = _find_owner(files, loaded, start, member)
        wanted_files = files.missing - loaded.keys()
        wanted_classes = _next_classes(loaded, known_classes) - known_classes
        known_classes |= wanted_classes
        # A file that was still missing may define the member closer by.
        if not wanted_files and (owner is not None or not wanted_classes):
            return owner
    return None
