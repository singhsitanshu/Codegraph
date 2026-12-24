"""Rule evaluation and what counts as newly introduced."""

from collections.abc import Iterable

from app.guardrails.check import check, evaluate
from app.guardrails.model import (
    Exemption,
    ImportEdge,
    ImportGraph,
    ImportKind,
    RawImport,
    Rule,
    RuleSet,
)

MODULES = {"models": ("models/**",), "services": ("services/**",), "web": ("web/**",)}
BELOW = Rule("below", ("models",), ("services",))


def edge(source: str, target: str, line: int = 1, kind: ImportKind = ImportKind.RUNTIME) -> ImportEdge:
    return ImportEdge(source, target, line, f"import {target}", kind)


def graph(
    *edges: ImportEdge, files: Iterable[str] = (), generated: Iterable[str] = (), unresolved: tuple = ()
) -> ImportGraph:
    # Targets without an extension are directories, as for Go.
    ends = {p for e in edges for p in (e.source, e.target) if "." in p.rsplit("/", 1)[-1]}
    return ImportGraph("c", frozenset(ends | set(files)), tuple(sorted(edges)), frozenset(generated), unresolved)


def rules(*items: Rule, modules: dict = MODULES, exclude: tuple = ()) -> RuleSet:
    return RuleSet(modules, items or (BELOW,), exclude)


def pairs(violations: Iterable) -> list[tuple[str, str]]:
    return [(v.edge.source, v.edge.target) for v in violations]


# -- evaluate -------------------------------------------------------------


def test_only_the_forbidden_direction_breaks_a_rule() -> None:
    found = evaluate(rules(), graph(edge("models/a.py", "services/b.py"), edge("services/b.py", "models/a.py")))
    assert pairs(found) == [("models/a.py", "services/b.py")]
    assert (found[0].source_module, found[0].target_module) == ("models", "services")


def test_directory_targets() -> None:
    assert evaluate(rules(), graph(edge("models/a.go", "services")))
    assert evaluate(rules(), graph(edge("models/a.go", "services/x"), files=["services/x/x.go"]))


def test_directory_target_needs_all_its_files_in_the_module() -> None:
    modules = {"models": ("models/**",), "services": ("services/a*.go",)}
    g = graph(edge("models/a.go", "services"), files=["services/a1.go", "services/b.go"])
    assert not evaluate(rules(modules=modules), g)
    # Only files directly in the directory are part of the package.
    modules["services"] = ("services/*",)
    g = graph(edge("models/a.go", "services/x"), files=["services/a1.go", "services/x/b.go"])
    assert not evaluate(rules(modules=modules), g)


def test_source_inside_targets_is_not_a_violation() -> None:
    modules = {"app": ("app/**",), "core": ("app/core/**",)}
    g = graph(edge("app/x.py", "app/core/a.py"), edge("app/core/b.py", "app/core/a.py"))
    found = evaluate(rules(Rule("r", ("app",), ("core",)), modules=modules), g)
    assert pairs(found) == [("app/x.py", "app/core/a.py")]


def test_everything_rule_with_allowed() -> None:
    rule = Rule("r", ("*",), ("models",), allowed=("services",))
    g = graph(
        edge("services/a.py", "models/a.py"),
        edge("web/a.py", "models/a.py"),
        edge("main.py", "models/a.py"),
        edge("models/b.py", "models/a.py"),
    )
    assert [p[0] for p in pairs(evaluate(rules(rule), g))] == ["main.py", "web/a.py"]


def test_excluded_generated_and_type_only_are_skipped() -> None:
    g = graph(
        edge("models/a_test.go", "services/b.go"),
        edge("models/a.go", "services/testdata/b.go"),
        edge("models/old/a.py", "services/b.go"),
        edge("models/gen.go", "services/b.go"),
        edge("models/t.ts", "services/b.go", kind=ImportKind.TYPE_ONLY),
        generated=["models/gen.go"],
    )
    assert not evaluate(rules(exclude=("models/old/**",)), g)
    strict = Rule("r", ("models",), ("services",), include_type_only=True)
    assert pairs(evaluate(rules(strict, exclude=("models/old/**",)), g)) == [("models/t.ts", "services/b.go")]


def test_exemptions_need_both_sides() -> None:
    rule = Rule("r", ("models",), ("services",), exemptions=(Exemption("models/a.go", "services/x/**"),))
    g = graph(
        edge("models/a.go", "services/x"),
        edge("models/a.go", "services/y"),
        edge("models/b.go", "services/x"),
    )
    assert pairs(evaluate(rules(rule), g)) == [("models/a.go", "services/y"), ("models/b.go", "services/x")]


# -- check ----------------------------------------------------------------


def compare(base: ImportGraph, head: ImportGraph, renames: dict | None = None, **kwargs):
    return check(rules(), base, head, renames or {}, **kwargs)


def test_new_existing_and_resolved() -> None:
    base = graph(edge("models/a.py", "services/a.py", 3), edge("models/b.py", "services/a.py"))
    head = graph(edge("models/a.py", "services/a.py", 9), edge("models/c.py", "services/b.py"))
    result = compare(base, head)
    assert pairs(result.introduced) == [("models/c.py", "services/b.py")]
    assert pairs(result.existing) == [("models/a.py", "services/a.py")]
    assert pairs(result.resolved) == [("models/b.py", "services/a.py")]
    assert not result.passed


def test_second_import_of_the_same_pair_is_not_new() -> None:
    first = edge("models/a.py", "services/a.py", 1)
    result = compare(graph(first), graph(first, edge("models/a.py", "services/a.py", 40)))
    assert result.passed and len(result.existing) == 1


def test_renamed_source_and_target_stay_existing() -> None:
    result = compare(
        graph(edge("models/a.py", "services/a.py")),
        graph(edge("models/z/a.py", "services/z.py")),
        {"models/a.py": "models/z/a.py", "services/a.py": "services/z.py"},
    )
    assert result.passed and len(result.existing) == 1 and not result.resolved


def test_moving_a_file_into_a_lower_module_is_new() -> None:
    result = compare(
        graph(edge("web/a.py", "services/a.py")),
        graph(edge("models/a.py", "services/a.py")),
        {"web/a.py": "models/a.py"},
    )
    assert pairs(result.introduced) == [("models/a.py", "services/a.py")]


def test_renamed_go_package() -> None:
    old, new = ["services/x/a.go", "services/x/b.go", "services/x/c.go"], ["services/y/a.go", "services/y/b.go"]
    base = graph(edge("models/a.go", "services/x"), files=old)
    renames = dict(zip(old, new, strict=False))
    assert compare(base, graph(edge("models/a.go", "services/y"), files=new), renames).passed
    # The old directory survives with one file: neither half counts as new.
    both = graph(
        edge("models/a.go", "services/y"), edge("models/a.go", "services/x"), files=[*new, "services/x/c.go"]
    )
    assert compare(base, both, renames).passed


def test_reorganising_the_forbidden_module_is_not_new() -> None:
    # gitea a666829a: models was split into models/user, and every importer changed.
    base = graph(edge("models/a.go", "services"), files=["services/x.go"])
    head = graph(edge("models/a.go", "services/user"), files=["services/user/x.go"])
    result = compare(base, head)
    assert result.passed and pairs(result.existing) == [("models/a.go", "services/user")]


def test_a_second_forbidden_module_in_the_same_file_is_new() -> None:
    both = Rule("below", ("models",), ("services", "web"))
    base = graph(edge("models/a.py", "services/a.py"))
    head = graph(edge("models/a.py", "services/a.py"), edge("models/a.py", "web/a.py"))
    assert pairs(check(rules(both), base, head, {}).introduced) == [("models/a.py", "web/a.py")]


def test_import_that_moves_to_another_file_is_not_new_but_a_copy_is() -> None:
    base = graph(edge("models/a.py", "services/a.py"))
    moved = graph(edge("models/b.py", "services/a.py"), files=["models/a.py"])
    assert compare(base, moved).passed
    copied = graph(edge("models/a.py", "services/a.py"), edge("models/b.py", "services/a.py"))
    assert pairs(compare(base, copied).introduced) == [("models/b.py", "services/a.py")]
    # One import left, two arrived: one of them is new.
    grown = graph(edge("models/b.py", "services/a.py"), edge("models/c.py", "services/a.py"))
    assert len(compare(base, grown).introduced) == 1


def test_unresolved_counts_only_checked_changed_files() -> None:
    raw = RawImport("x", 1, "import x")
    same = ("models/same.py", raw)
    base = graph(files=["models/same.py", "models/a.py"], unresolved=(same,))
    unresolved = (("models/a.py", raw), same, ("tests/test_a.py", raw))
    head = graph(files=["models/same.py", "models/a.py", "tests/test_a.py"], unresolved=unresolved)
    assert compare(base, head).unresolved_in_changed_files == 1
    assert compare(base, head, changed={"models/same.py", "models/a.py"}).unresolved_in_changed_files == 2


def test_order_does_not_depend_on_input() -> None:
    edges = [edge(f"models/{n}.py", "services/a.py") for n in "cab"]
    head = graph(*edges)
    assert compare(graph(), head) == compare(graph(), head)
    assert [v.edge.source for v in compare(graph(), head).introduced] == ["models/a.py", "models/b.py", "models/c.py"]
