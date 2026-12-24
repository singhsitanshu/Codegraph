"""Build the import graph of one commit from git objects.

Per-blob facts are cached (memory, optionally sqlite). Resolution depends on the whole
path set, config files and declared packages, so edges are only reused from a previous
build when none of those changed.
"""

from __future__ import annotations

import json
import posixpath
import sqlite3
from collections import OrderedDict
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from app.guardrails.model import (
    FileFacts,
    ImportEdge,
    ImportGraph,
    ImportKind,
    LanguageAdapter,
    RawImport,
    Resolution,
    ResolutionStatus,
    ResolverContext,
)
from app.guardrails.snapshot import GitRepository, TreeEntry

# Bump when extraction or resolution changes, so stale on-disk facts are ignored.
ENGINE_VERSION = 2
MAX_SOURCE_BYTES = 1_500_000
_KEPT_STATES = 4

_Unresolved = tuple[tuple[str, RawImport], ...]


@dataclass(frozen=True, slots=True)
class _FileResult:
    blob: str
    edges: tuple[ImportEdge, ...]
    unresolved: _Unresolved
    external: int


@dataclass(frozen=True, slots=True)
class _State:
    """What a finished build depends on, and its per-file results."""

    paths: frozenset[str]
    configs: tuple[tuple[str, str], ...]
    packages: tuple[tuple[str, str | None], ...]
    results: dict[str, _FileResult]


def _facts_to_json(facts: FileFacts) -> str:
    return json.dumps(
        {
            "package": facts.package,
            "generated": facts.generated,
            "imports": [
                [i.specifier, i.line, i.statement, list(i.names), i.level, str(i.kind)]
                for i in facts.imports
            ],
        }
    )


def _facts_from_json(text: str) -> FileFacts:
    data = json.loads(text)
    imports = tuple(
        RawImport(spec, line, stmt, tuple(names), level, ImportKind(kind))
        for spec, line, stmt, names, level, kind in data["imports"]
    )
    return FileFacts(imports=imports, package=data["package"], generated=data["generated"])


class _FactStore:
    """In-memory facts keyed by (extension, blob), with an optional sqlite mirror."""

    def __init__(self, cache_dir: str | Path | None) -> None:
        self._memory: dict[tuple[str, str], FileFacts] = {}
        self._db: sqlite3.Connection | None = None
        if cache_dir is not None:
            directory = Path(cache_dir)
            directory.mkdir(parents=True, exist_ok=True)
            self._db = sqlite3.connect(directory / f"facts-v{ENGINE_VERSION}.sqlite")
            self._db.execute(
                "CREATE TABLE IF NOT EXISTS facts (key TEXT PRIMARY KEY, value TEXT NOT NULL)"
            )

    def get(self, extension: str, blob: str) -> FileFacts | None:
        key = (extension, blob)
        facts = self._memory.get(key)
        if facts is None and self._db is not None:
            row = self._db.execute(
                "SELECT value FROM facts WHERE key = ?", (f"{extension}:{blob}",)
            ).fetchone()
            if row is not None:
                try:
                    facts = _facts_from_json(row[0])
                except (ValueError, KeyError, TypeError):
                    facts = None
                if facts is not None:
                    self._memory[key] = facts
        return facts

    def put(self, extension: str, blob: str, facts: FileFacts) -> None:
        self._memory[(extension, blob)] = facts
        if self._db is not None:
            self._db.execute(
                "INSERT OR REPLACE INTO facts VALUES (?, ?)",
                (f"{extension}:{blob}", _facts_to_json(facts)),
            )

    def flush(self) -> None:
        if self._db is not None:
            self._db.commit()

    def close(self) -> None:
        if self._db is not None:
            self._db.commit()
            self._db.close()
            self._db = None


def _extension(path: str) -> str:
    return posixpath.splitext(path)[1].lower()


class GraphBuilder:
    def __init__(
        self,
        repo: GitRepository,
        adapters: Sequence[LanguageAdapter] | None = None,
        cache_dir: str | Path | None = None,
        max_source_bytes: int = MAX_SOURCE_BYTES,
    ) -> None:
        if adapters is None:
            from app.guardrails.languages import load_adapters

            adapters = load_adapters()
        self.repo = repo
        self.adapters = tuple(adapters)
        self.max_source_bytes = max_source_bytes
        self._by_extension: dict[str, tuple[LanguageAdapter, str]] = {}
        for adapter in self.adapters:
            for ext in adapter.extensions:
                normalized = ext.lower() if ext.startswith(".") else f".{ext.lower()}"
                self._by_extension.setdefault(normalized, (adapter, ext))
        self._config_names = frozenset(n for a in self.adapters for n in a.config_names)
        self._store = _FactStore(cache_dir)
        self._oversize: dict[str, bool] = {}
        self._graphs: OrderedDict[str, ImportGraph] = OrderedDict()
        self._states: OrderedDict[str, _State] = OrderedDict()
        self.reused_files = 0  # files whose edges came from a previous build; for tests and timing

    def close(self) -> None:
        self._store.close()

    def is_source(self, path: str) -> bool:
        return _extension(path) in self._by_extension

    def is_config(self, path: str) -> bool:
        return posixpath.basename(path) in self._config_names

    # -- build ------------------------------------------------------------

    def build(self, ref: str) -> ImportGraph:
        commit = self.repo.resolve(ref)
        graph = self._graphs.get(commit)
        if graph is not None:
            return graph

        entries = self.repo.tree_entries(commit)
        blobs = {path: entry.sha for path, entry in entries.items()}
        paths = frozenset(blobs)
        sources = sorted(p for p, e in entries.items() if self.is_source(p) and not self._too_big(e))

        facts_by_path: dict[str, FileFacts] = {}
        for path in sources:
            facts_by_path[path] = self._facts(path, blobs[path])
        self._store.flush()

        configs = tuple(sorted((p, blobs[p]) for p in paths if self.is_config(p)))
        packages = tuple((p, facts_by_path[p].package) for p in sources if facts_by_path[p].package)
        previous = self._reusable_state(paths, configs, packages)

        context = ResolverContext(
            paths=paths,
            read=lambda p: self.repo.read_blob(blobs[p]) if p in blobs else _missing(p),
            facts=lambda p: facts_by_path[p] if p in facts_by_path else FileFacts(),
        )
        resolvers: dict[str, object] = {}

        results: dict[str, _FileResult] = {}
        for path in sources:
            blob = blobs[path]
            old = previous.results.get(path) if previous else None
            if old is not None and old.blob == blob:
                results[path] = old
                self.reused_files += 1
                continue
            adapter, _ = self._by_extension[_extension(path)]
            resolver = resolvers.get(adapter.name)
            if resolver is None:
                resolver = resolvers[adapter.name] = adapter.resolver(context)
            results[path] = self._resolve_file(path, blob, facts_by_path[path], resolver)

        graph = self._assemble(commit, sources, facts_by_path, results)
        self._remember(commit, graph, _State(paths, configs, packages, results))
        return graph

    def _too_big(self, entry: TreeEntry) -> bool:
        if entry.size >= 0:
            return entry.size > self.max_source_bytes
        # Size unknown (partial clone): read it once and remember the verdict.
        if entry.sha not in self._oversize:
            self._oversize[entry.sha] = len(self.repo.read_blob(entry.sha)) > self.max_source_bytes
        return self._oversize[entry.sha]

    def _facts(self, path: str, blob: str) -> FileFacts:
        extension = _extension(path)
        adapter, original = self._by_extension[extension]
        facts = self._store.get(extension, blob)
        if facts is None:
            try:
                facts = adapter.extract(original, self.repo.read_blob(blob))
            except Exception:
                # One unparsable file must not take the whole graph down.
                facts = FileFacts()
            self._store.put(extension, blob, facts)
        return facts

    def _reusable_state(
        self,
        paths: frozenset[str],
        configs: tuple[tuple[str, str], ...],
        packages: tuple[tuple[str, str | None], ...],
    ) -> _State | None:
        for state in reversed(self._states.values()):
            if state.paths == paths and state.configs == configs and state.packages == packages:
                return state
        return None

    def _remember(self, commit: str, graph: ImportGraph, state: _State) -> None:
        self._graphs[commit] = graph
        self._states[commit] = state
        while len(self._graphs) > _KEPT_STATES:
            self._graphs.popitem(last=False)
        while len(self._states) > _KEPT_STATES:
            self._states.popitem(last=False)

    @staticmethod
    def _resolve_file(path: str, blob: str, facts: FileFacts, resolver: object) -> _FileResult:
        edges: set[ImportEdge] = set()
        unresolved: list[tuple[str, RawImport]] = []
        external = 0
        for raw in facts.imports:
            try:
                resolution: Resolution = resolver.resolve(path, raw)  # type: ignore[attr-defined]
            except Exception:
                resolution = Resolution(ResolutionStatus.UNRESOLVED)
            if resolution.status is ResolutionStatus.EXTERNAL:
                external += 1
            elif resolution.status is ResolutionStatus.UNRESOLVED or not resolution.targets:
                unresolved.append((path, raw))
            else:
                targets = [t for t in resolution.targets if t != path]
                for target in targets:
                    edges.add(ImportEdge(path, target, raw.line, raw.statement, raw.kind))
        return _FileResult(blob, tuple(sorted(edges)), tuple(unresolved), external)

    @staticmethod
    def _assemble(
        commit: str,
        sources: list[str],
        facts_by_path: dict[str, FileFacts],
        results: dict[str, _FileResult],
    ) -> ImportGraph:
        edges: list[ImportEdge] = []
        unresolved: list[tuple[str, RawImport]] = []
        external = 0
        for path in sources:  # sources are sorted, and each file's edges are too
            result = results[path]
            edges.extend(result.edges)
            unresolved.extend(result.unresolved)
            external += result.external
        unresolved.sort(key=lambda u: (u[0], u[1].line, u[1].statement, u[1].specifier))
        return ImportGraph(
            commit=commit,
            files=frozenset(sources),
            edges=tuple(edges),
            generated=frozenset(p for p in sources if facts_by_path[p].generated),
            unresolved=tuple(unresolved),
            external_count=external,
        )


def _missing(path: str) -> bytes:
    raise FileNotFoundError(path)
