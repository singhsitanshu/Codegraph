"""What is proposed, and, as important, what is not."""

from app.guardrails.model import ImportEdge, ImportGraph, ImportKind
from app.guardrails.suggest import suggest


def files(directory: str, n: int, ext: str = "py") -> list[str]:
    return [f"{directory}/f{i}.{ext}" for i in range(n)]


def uses(source: str, target: str, n: int, ext: str = "py", kind: ImportKind = ImportKind.RUNTIME):
    """n files of source import one file of target."""
    return [
        ImportEdge(f"{source}/f{i}.{ext}", f"{target}/f0.{ext}", 1, f"import {target}", kind) for i in range(n)
    ]


def graph(sizes: dict[str, int], *edges: list[ImportEdge], ext: str = "py") -> ImportGraph:
    every = [f for d, n in sizes.items() for f in files(d, n, ext)]
    return ImportGraph("c", frozenset(every), tuple(sorted(e for es in edges for e in es)))


def shape(suggestions) -> set[tuple[tuple[str, ...], tuple[str, ...]]]:
    return {(s.rule.sources, s.rule.targets) for s in suggestions}


def test_one_way_traffic_is_proposed_in_plain_language() -> None:
    now = graph({"app/services": 50, "app/models": 10}, uses("app/services", "app/models", 42))
    (found,) = suggest(now, [now] * 4)
    assert shape([found]) == {(("models",), ("services",))}
    assert found.modules == {"models": ("app/models/**",), "services": ("app/services/**",)}
    assert found.explanation == (
        "42 files in services import models; nothing in models imports services. "
        "Held in all 4 earlier snapshots."
    )
    assert (found.supporting_imports, found.history_checked, found.violations) == (42, 4, ())


def test_absence_weak_support_and_two_way_traffic_are_not_proposed() -> None:
    sizes = {"a": 30, "b": 30}
    assert suggest(graph(sizes)) == ()
    assert suggest(graph(sizes, uses("a", "b", 5))) == ()
    assert suggest(graph(sizes, uses("a", "b", 20), uses("b", "a", 10))) == ()
    assert suggest(ImportGraph("c", frozenset(), ())) == ()


def test_near_perfect_direction_lists_existing_debt() -> None:
    now = graph({"services": 50, "models": 20}, uses("services", "models", 40), uses("models", "services", 2))
    (found,) = suggest(now)
    assert len(found.violations) == 2
    assert "only 2 files in models import services (2 imports, listed as existing debt)" in found.explanation


def test_debt_is_judged_against_the_size_of_the_lower_module() -> None:
    now = graph({"services": 50, "models": 4}, uses("services", "models", 40), uses("models", "services", 2))
    assert suggest(now) == ()


def test_foundation_becomes_one_rule_without_the_indebted_module() -> None:
    names = ["alpha", "beta", "gamma"]
    now = graph(
        {**dict.fromkeys(names, 20), "core": 20, "delta": 40},
        *(uses(n, "core", 6) for n in names),
        uses("delta", "core", 30),
        uses("core", "delta", 1),
    )
    found = {s.rule.sources: s for s in suggest(now) if not s.violations}
    assert found[("core",)].rule.targets == ("alpha", "beta", "gamma")
    assert found[("core",)].supporting_imports == 18
    assert (("core",), ("delta",)) in shape(s for s in suggest(now) if s.violations)


def test_modules_with_the_same_users_share_a_rule() -> None:
    now = graph({"api": 30, "models": 5, "utils": 5}, uses("api", "models", 10), uses("api", "utils", 12))
    assert shape(suggest(now)) == {(("models", "utils"), ("api",))}


def test_many_type_only_imports_backwards_mean_no_boundary() -> None:
    sizes = {"ui": 40, "api": 40}
    back = uses("api", "ui", 10, kind=ImportKind.TYPE_ONLY)
    assert suggest(graph(sizes, uses("ui", "api", 20), back)) == ()
    (found,) = suggest(graph(sizes, uses("ui", "api", 20), back[:1]))
    assert not found.violations and "apart from type-only imports in 1 file" in found.explanation


def test_wrappers_are_descended_and_names_stay_short() -> None:
    root = "src/main/java/com/acme/shop"
    now = graph({f"{root}/web": 20, f"{root}/domain": 10}, uses(f"{root}/web", f"{root}/domain", 12, "java"), ext="java")
    (found,) = suggest(now)
    assert found.modules["domain"] == (f"{root}/domain/**",)


def test_containers_are_compared_across_and_nested_levels_are_seen() -> None:
    now = graph(
        {"packages/ui": 10, "packages/core": 5, "apps/web": 30, "apps/web/pages": 20, "apps/web/data": 10},
        uses("apps/web", "packages/ui", 12),
        uses("apps/web/pages", "apps/web/data", 12),
    )
    assert (("data",), ("pages",)) in shape(suggest(now))
    assert (("packages",), ("apps",)) in shape(suggest(now))
    # ui below web follows from packages below apps, so it is not repeated.
    assert (("ui",), ("web",)) not in shape(suggest(now))


def test_same_basename_gets_a_longer_name() -> None:
    now = graph(
        {"one/api": 20, "one/db": 5, "two/api": 20, "two/db": 5},
        uses("one/api", "one/db", 10),
        uses("two/api", "two/db", 10),
    )
    assert shape(suggest(now)) == {(("one/db",), ("one/api",)), (("two/db",), ("two/api",))}


def test_tests_and_examples_are_ignored() -> None:
    now = graph(
        {"core": 10, "tests": 40, "examples": 40}, uses("tests", "core", 30), uses("examples", "core", 30)
    )
    assert suggest(now) == ()


def test_go_import_cycles_are_left_to_the_compiler() -> None:
    edges = [ImportEdge(f"api/f{i}.go", "store", 1, "x") for i in range(10)]
    now = graph({"api": 12, "store": 5}, edges, ext="go")
    assert suggest(now) == ()
    # With a second package inside, the reverse import would compile.
    assert suggest(graph({"api": 12, "store": 5, "store/sql": 2}, edges, ext="go"))


def test_history_changes_rank_and_ignores_absent_modules() -> None:
    sizes = {"one/api": 20, "one/db": 5, "two/api": 20, "two/db": 5}
    links = uses("one/api", "one/db", 10), uses("two/api", "two/db", 10)
    now = graph(sizes, *links)
    broken = graph(sizes, *links, uses("one/db", "one/api", 1))
    first, second = suggest(now, [broken, broken])
    assert first.rule.sources == ("two/db",) and first.score > second.score
    assert "Held in 0 of 2 earlier snapshots." in second.explanation
    before_one = graph({"two/api": 20, "two/db": 5}, links[1])
    checked = {s.rule.sources[0]: s.history_checked for s in suggest(now, [before_one])}
    assert checked == {"one/db": 0, "two/db": 1}


def test_old_debt_still_present_does_not_count_as_broken() -> None:
    now = graph({"services": 50, "models": 20}, uses("services", "models", 40), uses("models", "services", 1))
    assert "Held in the 1 earlier snapshot" in suggest(now, [now])[0].explanation


def test_independent_siblings_need_a_shared_dependency() -> None:
    plugins = [f"plugins/{n}" for n in "abcd"]
    sizes = {**dict.fromkeys(plugins, 6), "core": 5}
    shared = [uses(p, "core", 3) for p in plugins]
    assert suggest(graph(sizes)) == ()
    found = suggest(graph(sizes, *shared))
    assert found[0].rule.sources == ("core",)
    siblings = next(s for s in found if s.rule.sources == ("a",))
    assert siblings.rule.targets == ("b", "c", "d")
    assert siblings.explanation == "a, b, c and d all use core, but none of them imports another."
    crossed = suggest(graph(sizes, *shared, uses("plugins/a", "plugins/b", 1)))
    assert ("a",) not in {s.rule.sources for s in crossed}


def test_limit_and_determinism() -> None:
    sizes = {f"{t}/{m}": 12 for t in "abcde" for m in ("api", "db")}
    now = graph(sizes, *(uses(f"{t}/api", f"{t}/db", 10) for t in "abcde"))
    found = suggest(now, limit=3)
    assert [s.rule.id for s in found] == ["a-db-below-a-api", "b-db-below-b-api", "c-db-below-c-api"]
    assert found == suggest(now, limit=3)
