"""Rule evaluation and what counts as newly introduced."""

from collections.abc import Iterable

import pytest

from app.guardrails.check import check, evaluate
from app.guardrails.model import (
    Exemption,
    ImportEdge,
    ImportGraph,
    ImportKind,
    Mode,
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


def test_second_import_of_the_same_pair_is_not_new() -> None:
    first = edge("models/a.py", "services/a.py", 1)
    result = compare(graph(first), graph(first, edge("models/a.py", "services/a.py", 40)))
    assert not result.introduced and len(result.existing) == 1


def test_renamed_source_and_target_stay_existing() -> None:
    result = compare(
        graph(edge("models/a.py", "services/a.py")),
        graph(edge("models/z/a.py", "services/z.py")),
        {"models/a.py": "models/z/a.py", "services/a.py": "services/z.py"},
    )
    assert not result.introduced and len(result.existing) == 1 and not result.resolved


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
    assert not compare(base, graph(edge("models/a.go", "services/y"), files=new), renames).introduced
    # The old directory survives with one file: neither half counts as new.
    both = graph(
        edge("models/a.go", "services/y"), edge("models/a.go", "services/x"), files=[*new, "services/x/c.go"]
    )
    assert not compare(base, both, renames).introduced


def test_reorganising_the_forbidden_module_is_not_new() -> None:
    # gitea a666829a: models was split into models/user, and every importer changed.
    base = graph(edge("models/a.go", "services"), files=["services/x.go"])
    head = graph(edge("models/a.go", "services/user"), files=["services/user/x.go"])
    result = compare(base, head)
    assert not result.introduced and pairs(result.existing) == [("models/a.go", "services/user")]


def test_a_second_forbidden_module_in_the_same_file_is_new() -> None:
    both = Rule("below", ("models",), ("services", "web"))
    base = graph(edge("models/a.py", "services/a.py"))
    head = graph(edge("models/a.py", "services/a.py"), edge("models/a.py", "web/a.py"))
    assert pairs(check(rules(both), base, head, {}).introduced) == [("models/a.py", "web/a.py")]


def test_import_that_moves_to_another_file_is_not_new_but_a_copy_is() -> None:
    base = graph(edge("models/a.py", "services/a.py"))
    moved = graph(edge("models/b.py", "services/a.py"), files=["models/a.py"])
    assert not compare(base, moved).introduced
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


# -- edited rules ---------------------------------------------------------


def moved_folder(new_glob: str) -> RuleSet:
    return rules(modules={**MODULES, "services": (new_glob,)})


def test_moving_a_folder_together_with_its_glob_introduces_nothing() -> None:
    # ef-cms 4140d23251: the persistence folder moved, and so did its path in the rules.
    base = graph(edge("models/a.py", "services/a.py"), edge("models/b.py", "services/b.py"))
    head = graph(edge("models/a.py", "core/services/a.py"), edge("models/b.py", "core/services/b.py"))
    renames = {f"services/{n}.py": f"core/services/{n}.py" for n in "ab"}
    after = moved_folder("core/services/**")
    assert len(check(after, base, head, renames).introduced) == 2  # what used to happen
    result = check(after, base, head, renames, base_ruleset=rules())
    assert not result.introduced and len(result.existing) == 2

    # A new importer in the same change still counts, next to those that were there.
    more = graph(*head.edges, edge("models/c.py", "core/services/a.py"))
    result = check(after, base, more, renames, base_ruleset=rules())
    assert pairs(result.introduced) == [("models/c.py", "core/services/a.py")]
    # It is not the first, although base had nothing under the new globs.
    assert not result.notes


def test_moving_a_file_into_a_lower_module_is_new_even_if_the_rules_change_too() -> None:
    result = check(
        moved_folder("core/services/**"),
        graph(edge("web/a.py", "services/a.py")),
        graph(edge("models/a.py", "core/services/a.py")),
        {"web/a.py": "models/a.py", "services/a.py": "core/services/a.py"},
        base_ruleset=rules(),
    )
    assert len(result.introduced) == 1


def test_narrowing_a_blocking_rule_gives_no_cover_to_a_new_import() -> None:
    block = Rule("below", ("models",), ("services",), mode=Mode.BLOCK)
    base = graph(edge("models/a.py", "services/open.py"))
    head = graph(*base.edges, edge("models/a.py", "services/secret/x.py"))
    narrowed = rules(block, modules={**MODULES, "services": ("services/secret/**",)})
    result = check(narrowed, base, head, {}, base_ruleset=rules(block))
    assert pairs(result.introduced) == [("models/a.py", "services/secret/x.py")] and result.blocked


# -- notes ----------------------------------------------------------------


def test_one_note_per_pair_of_modules() -> None:
    both = Rule("below", ("models",), ("services", "web"))
    head = graph(
        edge("models/a.py", "services/a.py"),
        edge("models/b.py", "services/a.py"),
        edge("models/a.py", "web/a.py", 2),
    )
    notes = check(rules(both), graph(), head, {}).notes
    assert [(n.source_module, n.target_module, len(n.imports), n.first) for n in notes] == [
        ("models", "services", 2, True),
        ("models", "web", 1, True),
    ]


def test_one_statement_reaching_two_files_is_one_import() -> None:
    first, second = (ImportEdge("models/a.py", f"services/{n}.py", 1, "from services import a, b") for n in "ab")
    (note,) = compare(graph(), graph(first, second)).notes
    assert [i.targets for i in note.imports] == [("services/a.py", "services/b.py")]


def test_advice_is_given_only_for_the_first_import_of_any_kind() -> None:
    new = edge("models/new.py", "services/a.py")
    exempted = Rule("r", ("models",), ("services",), exemptions=(Exemption("models/known.py", "services/**"),))

    def advised(*before: ImportEdge, **kwargs) -> bool:
        return bool(check(rules(exempted), graph(*before, **kwargs), graph(*before, new, **kwargs), {}).notes)

    assert advised()
    assert advised(edge("services/a.py", "models/a.py"))
    assert not advised(edge("models/a.py", "services/b.py"))
    assert not advised(edge("models/known.py", "services/a.py"))
    assert not advised(edge("models/t.py", "services/a.py", kind=ImportKind.TYPE_ONLY))
    assert not advised(edge("models/vendor/a.py", "services/a.py"))
    assert not advised(edge("models/gen.py", "services/a.py"), generated=["models/gen.py"])


def test_tests_do_not_use_up_the_first_import_but_are_mentioned() -> None:
    new = edge("models/new.py", "services/a.py")
    for before in (edge("models/tests/test_a.py", "services/a.py"), edge("models/a.py", "services/testdata/a.py")):
        (note,) = compare(graph(before), graph(before, new)).notes
        assert note.first and note.tests_did
    assert not compare(graph(), graph(new)).notes[0].tests_did


def test_first_sees_a_package_only_partly_in_the_module() -> None:
    modules = {**MODULES, "services": ("services/a*.go",)}
    files = ["services/a1.go", "services/b.go"]
    base = graph(edge("models/x.go", "services"), files=files)
    head = graph(*base.edges, edge("models/y.go", "services/a1.go"), files=files)
    result = check(rules(modules=modules), base, head, {})
    assert result.introduced and not result.notes


def test_first_for_a_rule_about_everything_else() -> None:
    rule = Rule("r", ("*",), ("models",), allowed=("services",))
    new = edge("web/a.py", "models/a.py")
    assert check(rules(rule), graph(), graph(new), {}).notes[0].first
    allowed = edge("services/a.py", "models/a.py")
    assert not check(rules(rule), graph(allowed), graph(allowed, new), {}).notes


def test_blocking_rules_catch_every_new_crossing_and_come_first() -> None:
    advise = Rule("a", ("models",), ("web",))
    block = Rule("b", ("models",), ("services",), mode=Mode.BLOCK)
    base = graph(edge("models/a.py", "services/a.py"))
    head = graph(*base.edges, edge("models/b.py", "services/a.py"), edge("models/b.py", "web/a.py"))
    result = check(rules(advise, block), base, head, {})
    assert [(n.rule.id, n.first) for n in result.notes] == [("b", False), ("a", True)]
    assert result.blocked


def test_evidence_counts_the_usual_direction_and_spots_loops() -> None:
    usual = [edge(f"services/{n}.py", "models/a.py") for n in "abc"]
    base = graph(*usual, edge("services/tests/test_x.py", "models/a.py"))
    (note,) = compare(base, graph(*base.edges, edge("models/b.py", "services/a.py"))).notes
    assert (note.opposite_files, note.loop, note.imports[0].returned) == (3, True, False)
    (note,) = compare(base, graph(*base.edges, edge("models/a.py", "services/a.py"))).notes
    assert note.imports[0].returned
    # The change also turned the usual imports around, so no loop is left.
    (note,) = compare(base, graph(edge("models/b.py", "services/a.py"))).notes
    assert (note.opposite_files, note.loop) == (3, False)


# -- code that only moved -------------------------------------------------

BLOCK = Rule("below", ("models",), ("services",), mode=Mode.BLOCK)


@pytest.mark.parametrize(
    ("before", "after", "renames"),
    [
        # The importing file moved: baed7ab63ae2, 28846205e24e, 9061ddcb5b5b in screen-1.
        (("web/a.py", "services/x.py"), ("models/a.py", "services/x.py"), {"web/a.py": "models/a.py"}),
        # The imported file moved.
        (("models/a.py", "web/x.py"), ("models/a.py", "services/x.py"), {"web/x.py": "services/x.py"}),
        # A test helper became production code: 6a3b9c662b51.
        (
            ("models/test/a.py", "services/x.py"),
            ("models/a.py", "services/x.py"),
            {"models/test/a.py": "models/a.py"},
        ),
        # Both moved, but only the first of the moves changed module.
        (
            ("web/a.py", "services/x.py"),
            ("models/a.py", "services/z/x.py"),
            {"web/a.py": "models/a.py", "services/x.py": "services/z/x.py"},
        ),
    ],
)
def test_moved_code_is_silent_unless_the_rule_blocks(
    before: tuple[str, str], after: tuple[str, str], renames: dict[str, str]
) -> None:
    base, head = graph(edge(*before)), graph(edge(*after))
    assert compare(base, head, renames).introduced and not compare(base, head, renames).notes
    (note,) = check(rules(BLOCK), base, head, renames).notes
    assert note.imports[0].moved == (next(iter(renames.items())),)


def test_java_neighbours_that_part_ways_only_moved() -> None:
    # fa2917d397e5: inside one package Java needs no import, so base shows none.
    base = graph(files=["models/Snapshot.java", "models/Update.java", "models/sub/Other.java"])
    head = graph(edge("models/Snapshot.java", "services/Update.java"))
    renames = {"models/Update.java": "services/Update.java"}
    assert not compare(base, head, renames).notes
    assert check(rules(BLOCK), base, head, renames).notes[0].imports[0].moved == tuple(renames.items())
    # From another package it would have needed one, so there it is new.
    assert compare(base, graph(edge("models/sub/Other.java", "services/Update.java")), renames).notes


def test_a_new_import_is_not_excused_by_a_move_beside_it() -> None:
    base = graph(edge("web/a.py", "services/x.py"))
    head = graph(edge("models/a.py", "services/x.py"), edge("models/b.py", "services/x.py"))
    (note,) = compare(base, head, {"web/a.py": "models/a.py"}).notes
    assert [i.edge.source for i in note.imports] == ["models/b.py"]


def test_a_new_import_in_a_moved_file_is_new() -> None:
    renames, head = {"web/a.py": "models/a.py"}, graph(edge("models/a.py", "services/x.py"))
    assert compare(graph(files=["web/a.py", "services/x.py"]), head, renames).notes
    # A type that is now needed at run time is a new dependency as well.
    typed = graph(edge("web/a.py", "services/x.py", kind=ImportKind.TYPE_ONLY))
    assert compare(typed, head, renames).notes
