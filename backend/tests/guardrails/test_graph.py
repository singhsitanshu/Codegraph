from __future__ import annotations

import random
from pathlib import Path

from app.guardrails.graph import ENGINE_VERSION, GraphBuilder
from app.guardrails.model import (
    FileFacts,
    ImportKind,
    RawImport,
    Resolution,
    ResolutionStatus,
    ResolverContext,
)
from app.guardrails.snapshot import GitRepository
from tests.guardrails.test_snapshot import commit, git, init


class _ToyResolver:
    """`import a/b` -> <root>a/b.toy; `use P` -> every file declaring package P."""

    def __init__(self, context: ResolverContext) -> None:
        self.context = context
        config = context.read("toy.cfg").decode() if "toy.cfg" in context.paths else ""
        self.root = config.partition("root=")[2].strip()

    def resolve(self, source_path: str, raw: RawImport) -> Resolution:
        kind, _, name = raw.specifier.partition(":")
        if kind == "ext":
            return Resolution(ResolutionStatus.EXTERNAL)
        if kind == "use":
            hits = sorted(
                p for p in self.context.paths
                if p.endswith(".toy") and self.context.facts(p).package == name
            )
            return Resolution(ResolutionStatus.INTERNAL, tuple(hits)) if hits else Resolution(ResolutionStatus.UNRESOLVED)
        target = f"{self.root}{name}.toy"
        if target in self.context.paths:
            return Resolution(ResolutionStatus.INTERNAL, (target,))
        return Resolution(ResolutionStatus.UNRESOLVED)


class ToyAdapter:
    name = "toy"
    extensions = frozenset({".toy"})
    config_names = frozenset({"toy.cfg"})

    def __init__(self) -> None:
        self.extracted = 0

    def extract(self, extension: str, source: bytes) -> FileFacts:
        self.extracted += 1
        imports, package, generated = [], None, False
        for number, line in enumerate(source.decode().splitlines(), 1):
            word, _, rest = line.strip().partition(" ")
            if word == "package":
                package = rest
            elif word == "gen":
                generated = True
            elif word in ("import", "use", "ext"):
                spec = f"{word}:{rest}"
                kind = ImportKind.TYPE_ONLY if rest.endswith("!") else ImportKind.RUNTIME
                imports.append(RawImport(spec.rstrip("!"), number, line.strip(), kind=kind))
        return FileFacts(tuple(imports), package, generated)

    def resolver(self, context: ResolverContext) -> _ToyResolver:
        return _ToyResolver(context)


def _builder(repo: GitRepository, **kw: object) -> GraphBuilder:
    return GraphBuilder(repo, [ToyAdapter()], **kw)  # type: ignore[arg-type]


def test_edges_are_sorted_deduped_without_self_loops(tmp_path: Path) -> None:
    root = init(tmp_path / "r")
    head = commit(root, {
        "b.toy": "import a\nimport a\nimport b\nimport nowhere\next requests\n",
        "a.toy": "gen\nimport b\n",
        "c.go": "ignored",
    })
    with GitRepository(root) as repo:
        graph = _builder(repo).build(head)
    assert graph.files == {"a.toy", "b.toy"}
    assert [(e.source, e.target, e.line) for e in graph.edges] == [("a.toy", "b.toy", 2), ("b.toy", "a.toy", 1), ("b.toy", "a.toy", 2)]
    assert graph.generated == {"a.toy"}
    assert [(p, r.specifier) for p, r in graph.unresolved] == [("b.toy", "import:nowhere")]
    assert graph.external_count == 1


def test_large_files_are_skipped(tmp_path: Path) -> None:
    root = init(tmp_path / "r")
    head = commit(root, {"big.toy": "import small\n" + "x\n" * 100, "small.toy": "package s\n"})
    with GitRepository(root) as repo:
        graph = _builder(repo, max_source_bytes=50).build(head)
    assert graph.files == {"small.toy"}


def test_disk_cache_skips_extraction_and_is_versioned(tmp_path: Path) -> None:
    root = init(tmp_path / "r")
    head = commit(root, {"a.toy": "import b\n", "b.toy": "package b\n"})
    cache = tmp_path / "cache"
    with GitRepository(root) as repo:
        first = _builder(repo, cache_dir=cache)
        graph = first.build(head)
        first.close()
        second_adapter = ToyAdapter()
        second = GraphBuilder(repo, [second_adapter], cache_dir=cache)
        assert second.build(head) == graph
        assert second_adapter.extracted == 0
    assert (cache / f"facts-v{ENGINE_VERSION}.sqlite").exists()


def test_incremental_equals_from_scratch_over_random_history(tmp_path: Path) -> None:
    rng = random.Random(1234)
    root = init(tmp_path / "r")
    names = [f"{d}/f{i}" for d in ("src", "lib", "app") for i in range(6)]
    live: dict[str, str] = {}

    def body(self_name: str) -> str:
        lines = []
        if rng.random() < 0.3:
            lines.append(f"package p{rng.randrange(3)}")
        for _ in range(rng.randrange(4)):
            pick = rng.random()
            if pick < 0.6:
                lines.append(f"import {rng.choice(names)}")
            elif pick < 0.8:
                lines.append(f"use p{rng.randrange(3)}")
            elif pick < 0.9:
                lines.append(f"import {self_name}")
            else:
                lines.append("ext lib")
        return "\n".join(lines) + "\n"

    for name in names[:8]:
        live[f"{name}.toy"] = body(name)
    live["toy.cfg"] = "root=\n"
    head = commit(root, dict(live))

    incremental = _builder(GitRepository(root))
    reused_total = 0
    full_rebuilds = 0
    assert incremental.build(head) == _builder(GitRepository(root)).build(head)
    for step in range(40):
        op = rng.choice(["edit", "edit", "edit", "add", "delete", "rename", "config", "package"])
        changes: dict[str, str | None] = {}
        files = sorted(p for p in live if p.endswith(".toy"))
        if op == "edit":
            path = rng.choice(files)
            changes[path] = live[path] = body(path[:-4])
        elif op == "add":
            free = [n for n in names if f"{n}.toy" not in live]
            if free:
                path = f"{rng.choice(free)}.toy"
                changes[path] = live[path] = body(path[:-4])
        elif op == "delete" and len(files) > 3:
            path = rng.choice(files)
            changes[path] = None
            del live[path]
        elif op == "rename":
            free = [n for n in names if f"{n}.toy" not in live]
            if free:
                old, new = rng.choice(files), f"{rng.choice(free)}.toy"
                (root / new).parent.mkdir(parents=True, exist_ok=True)
                git(root, "mv", old, new)
                live[new] = live.pop(old)
        elif op == "config":
            live["toy.cfg"] = changes["toy.cfg"] = rng.choice(["root=\n", "root=src/\n", "root=lib/\n"])
        elif op == "package":
            path = rng.choice(files)
            changes[path] = live[path] = f"package p{rng.randrange(3)}\n" + live[path]
        sha = commit(root, changes, f"step {step}: {op}")
        before = incremental.reused_files
        got = incremental.build(sha)
        reused_total += incremental.reused_files - before
        full_rebuilds += incremental.reused_files == before
        want = _builder(GitRepository(root)).build(sha)
        assert got == want, f"step {step} ({op}) diverged"
    # Content-only edits must reuse; structural ones must not have been silently reused.
    assert reused_total > 0 and full_rebuilds > 0


def test_content_edit_reuses_untouched_files(tmp_path: Path) -> None:
    root = init(tmp_path / "r")
    first = commit(root, {f"f{i}.toy": "import f0\n" for i in range(5)} | {"f0.toy": "ext x\n"})
    second = commit(root, {"f1.toy": "import f0\nimport f2\n"})
    with GitRepository(root) as repo:
        builder = _builder(repo)
        builder.build(first)
        graph = builder.build(second)
        assert builder.reused_files == 4
        assert ("f1.toy", "f2.toy") in {(e.source, e.target) for e in graph.edges}
