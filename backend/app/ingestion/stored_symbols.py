"""The symbols of a stored repository, read only for the files a change depends on.

Resolving the calls of one file follows a few imports, so reading every file of
the repository would dominate an update. All paths are known up front; reading
a file that is not loaded notes it, and the caller loads it and resolves again
until a pass needs nothing more. That pass saw exactly what it would have seen
with every file loaded.
"""

from collections.abc import ItemsView, Iterable, Iterator, Mapping

from app.parsing.symbols.records import FileSymbols


# Files of these languages see each other without imports, so one needs them all.
_PACKAGE_EXTENSIONS = {"go": ".go", "java": ".java"}
_NOT_LOADED = FileSymbols()


class StoredSymbols(Mapping[str, FileSymbols]):
    """Symbols by path; ``missing`` collects the files read before being loaded."""

    def __init__(self, changed: Mapping[str, FileSymbols], stored_paths: Iterable[str]) -> None:
        self._loaded = dict(changed)
        self._paths = dict.fromkeys([*stored_paths, *changed])
        suffixes = tuple(
            extension
            for family, extension in _PACKAGE_EXTENSIONS.items()
            if any(symbols.family == family for symbols in changed.values())
        )
        self.missing = {
            path
            for path in self._paths
            if path not in changed and path.lower().endswith(suffixes)
        }

    def load(self, path: str, symbols: FileSymbols | None) -> None:
        """Add a requested file; one without readable symbols does not exist."""

        self.missing.discard(path)
        if symbols is None:
            self._paths.pop(path, None)
        else:
            self._loaded[path] = symbols

    def __getitem__(self, path: str) -> FileSymbols:
        symbols = self._loaded.get(path)
        if symbols is None:
            if path not in self._paths:
                raise KeyError(path)
            self.missing.add(path)
            return _NOT_LOADED
        return symbols

    def __contains__(self, path: object) -> bool:
        return path in self._paths

    def __iter__(self) -> Iterator[str]:
        return iter(self._paths)

    def __len__(self) -> int:
        return len(self._paths)

    def items(self) -> ItemsView[str, FileSymbols]:
        """Return the loaded files; package languages are loaded completely."""

        return self._loaded.items()
