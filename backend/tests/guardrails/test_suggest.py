"""What is proposed, and, as important, what is not."""

import pytest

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


def test_each_lower_module_gets_one_rule_with_its_debt_listed() -> None:
    names = ["alpha", "beta", "gamma"]
    now = graph(
        {**dict.fromkeys(names, 20), "core": 20, "delta": 40},
        *(uses(n, "core", 6) for n in names),
        uses("delta", "core", 30),
        uses("core", "delta", 1),
    )
    (found,) = suggest(now)
    assert shape([found]) == {(("core",), ("delta", "alpha", "beta", "gamma"))}
    assert found.supporting_imports == 48
    assert [e.target for e in found.violations] == ["delta/f0.py"]


def test_small_debts_may_not_add_up() -> None:
    # Each direction is fine alone, but together they are over a fifth of core.
    now = graph(
        {"core": 10, "a": 40, "b": 40},
        uses("a", "core", 30),
        uses("b", "core", 29),
        uses("core", "a", 2),
        [ImportEdge(f"core/f{i}.py", "b/f0.py", 1, "import b") for i in (5, 6)],
    )
    assert shape(suggest(now)) == {(("core",), ("a",))}


# -- layers implied by the order ------------------------------------------

LAYERS = {"api": 30, "services": 30, "models": 30}
CHAIN = uses("api", "services", 20), uses("services", "models", 20)


def test_a_layer_above_the_one_above_is_included_and_said_to_be_implied() -> None:
    found = {s.rule.sources: s for s in suggest(graph(LAYERS, *CHAIN))}
    models = found[("models",)]
    assert models.rule.targets == ("services", "api")
    assert models.supporting_imports == 20  # the implied module adds no evidence
    assert models.explanation == (
        "20 files in services import models; nothing in models imports services. "
        "api hardly uses models directly and is included because of the order: api sits above "
        "services, which sits above models, and nothing in models imports api."
    )
    assert found[("services",)].rule.targets == ("api",)


@pytest.mark.parametrize("kind", list(ImportKind))
def test_one_wrong_way_import_rules_out_an_implied_target(kind: ImportKind) -> None:
    now = graph(LAYERS, *CHAIN, uses("models", "api", 1, kind=kind))
    assert shape(suggest(now)) == {(("models",), ("services",)), (("services",), ("api",))}


def test_weak_links_imply_nothing() -> None:
    now = graph(LAYERS, uses("api", "services", 7), uses("services", "models", 20))
    assert shape(suggest(now)) == {(("models",), ("services",))}


def test_implication_runs_through_several_layers_but_not_past_a_broken_one() -> None:
    sizes = {**LAYERS, "cmd": 30}
    chain = *CHAIN, uses("cmd", "api", 20)
    assert (("models",), ("services", "api", "cmd")) in shape(suggest(graph(sizes, *chain)))
    broken = graph(sizes, *chain, uses("models", "api", 1))
    assert (("models",), ("services",)) in shape(suggest(broken))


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


def test_only_siblings_are_compared() -> None:
    now = graph(
        {"modules/log": 10, "modules/convert": 10, "models": 30},
        uses("models", "modules/log", 20),
        uses("modules/convert", "models", 10),
    )
    # models uses modules, so forbidding it modules/convert would go beyond the evidence.
    assert suggest(now) == ()


def test_nested_levels_are_seen() -> None:
    now = graph({"web/pages": 20, "web/data": 10, "docs": 5}, uses("web/pages", "web/data", 12))
    assert shape(suggest(now)) == {(("data",), ("pages",))}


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


def test_steady_debt_in_history_does_not_count_as_broken() -> None:
    sizes, link = {"services": 50, "models": 20}, uses("services", "models", 40)
    now = graph(sizes, link, uses("models", "services", 1))
    other = graph(sizes, link, [ImportEdge("models/f9.py", "services/f3.py", 1, "import services")])
    worse = graph(sizes, link, uses("models", "services", 2))
    (found,) = suggest(now, [other, worse])
    assert found.explanation.endswith("Held at least this well in 1 of 2 earlier snapshots.")


def test_main_layers_come_first_and_minor_helpers_are_left_out() -> None:
    now = graph(
        {"api": 300, "models": 200, "models/log": 5, "models/orm": 20},
        uses("api", "models", 100),
        uses("models/orm", "models/log", 20),
    )
    assert shape(suggest(now)) == {(("models",), ("api",))}


def test_limit_and_determinism() -> None:
    sizes = {f"{t}/{m}": 12 for t in "abcde" for m in ("api", "db")}
    now = graph(sizes, *(uses(f"{t}/api", f"{t}/db", 10) for t in "abcde"))
    found = suggest(now, limit=3)
    assert [s.rule.id for s in found] == ["a-db-below-a-api", "b-db-below-b-api", "c-db-below-c-api"]
    assert found == suggest(now, limit=3)
