"""Rule file parsing, writing and glob matching."""

import textwrap

import pytest

from app.guardrails.model import Exemption, Mode, Rule, RuleSet
from app.guardrails.rules import DEFAULT_EXCLUDE, PathMatcher, RuleError, dump_ruleset, load_ruleset

HEADER = "version: 1\nmodules:\n  a: ['a/**']\n  b: ['b/**']\n  c: ['c/**']\n"


def load(rules: str, header: str = HEADER) -> RuleSet:
    return load_ruleset(header + textwrap.dedent(rules))


@pytest.mark.parametrize(
    ("glob", "path", "expected"),
    [
        ("models/**", "models", True),
        ("models/**", "models/a/b.go", True),
        ("models/**", "models2/a.go", False),
        ("models/*", "models/a.go", True),
        ("models/*", "models/x/a.go", False),
        ("**/x/**", "x/a", True),
        ("**/x/**", "a/b/x", True),
        ("**/x/**", "a/xx/b", False),
        ("a/**/b.py", "a/b.py", True),
        ("a/**/b.py", "a/x/y/b.py", True),
        ("a/**/**", "a/x", True),
        ("**/**", "a/x", True),
        ("**", "a/x", True),
        ("app/[id]/**", "app/[id]/page.tsx", True),
        ("app/[id]/**", "app/i/page.tsx", False),
        ("a?.py", "ab.py", True),
        ("a.py", "aXpy", False),
    ],
)
def test_globs(glob: str, path: str, expected: bool) -> None:
    assert PathMatcher([glob]).matches(path) is expected


@pytest.mark.parametrize(
    "path",
    [
        "tests/a.py", "x/test/a.py", "x/__tests__/a.ts", "x/a_test.go", "x/test_a.py", "x/a_test.py",
        "conftest.py", "x/a.test.ts", "x/a.spec.ts", "m/src/test/java/A.java", "x/testdata/a.go",
        "fixtures/a.ts", "e2e/a.ts", "mocks/a.go", "x/a.stories.tsx", "vendor/x/a.go",
        "web/node_modules/a.js", "third_party/a.go", "x/a.pb.go",
        "web/integration-tests-public/a.ts", "e2e-tests/a.py", "x/acceptance-tests/a.go", "api_integration_tests/a.py",
    ],
)  # fmt: skip
def test_default_exclude_matches(path: str) -> None:
    assert PathMatcher(DEFAULT_EXCLUDE).matches(path)


@pytest.mark.parametrize("path", ["x/contest.py", "latest/a.go", "x/testing.go", "x/attest_a.py", "integration/a.py", "e2e-encryption/a.ts", "ab-tests/a.ts"])
def test_default_exclude_leaves_production_code(path: str) -> None:
    assert not PathMatcher(DEFAULT_EXCLUDE).matches(path)


def test_empty_matcher_matches_nothing() -> None:
    assert not PathMatcher([]).matches("")


def test_loads_every_field() -> None:
    ruleset = load(
        """
        exclude: ["legacy/**"]
        rules:
          - id: one
            from: [a, b]
            to: [c]
            reason: Because.
            except: [{from: a/x.py, to: "c/**", reason: Known}]
            type_imports: forbid
          - {id: two, from: "*", to: [c], allowed: [b]}
        """
    )
    assert ruleset.exclude == ("legacy/**",)
    assert ruleset.rules == (
        Rule("one", ("a", "b"), ("c",), "Because.", (), (Exemption("a/x.py", "c/**", "Known"),), True),
        Rule("two", ("*",), ("c",), allowed=("b",)),
    )
    assert load_ruleset(dump_ruleset(ruleset)) == ruleset


def test_layers_expand_to_lower_higher_pairs_and_round_trip() -> None:
    ruleset = load("rules: [{id: l, layers: [a, b, c], reason: Order}]")
    assert [(r.id, r.sources, r.targets) for r in ruleset.rules] == [
        ("l:b->a", ("b",), ("a",)),
        ("l:c->a", ("c",), ("a",)),
        ("l:c->b", ("c",), ("b",)),
    ]
    assert load_ruleset(dump_ruleset(ruleset)) == ruleset


def test_mode_defaults_to_advise_and_round_trips() -> None:
    ruleset = load(
        """
        rules:
          - {id: x, from: [a], to: [b]}
          - {id: y, from: [a], to: [c], mode: block}
          - {id: z, layers: [a, b], mode: block}
        """
    )
    assert [r.mode for r in ruleset.rules] == [Mode.ADVISE, Mode.BLOCK, Mode.BLOCK]
    assert load_ruleset(dump_ruleset(ruleset)) == ruleset


def test_round_trip_of_awkward_text() -> None:
    ruleset = RuleSet(
        {"on": ("src/[id]/**",), "123": ("ü/**",)},
        (Rule("no", ("on",), ("123",), "a: b\n# 'c' \"d\" " + "long " * 60),),
    )
    assert load_ruleset(dump_ruleset(ruleset)) == ruleset


def test_no_rules_yet_is_valid() -> None:
    assert load("rules:").rules == ()


@pytest.mark.parametrize(
    ("rules", "expected"),
    [
        ("rules: [{id: x, from: [a], to: [zz]}]", r"rules\[0\] \('x'\)\.to: unknown module 'zz'.*a, b, c"),
        ("rules: [{id: x, from: [zz], to: [a]}]", "unknown module 'zz'"),
        ("rules: [{id: x, from: [a], to: [b], frm: 1}]", "unknown key 'frm'"),
        ("rules: [{id: x, from: [a], to: [b]}, {id: x, from: [b], to: [a]}]", "used twice"),
        ("rules: [{id: x, from: a, to: [b]}]", "expected a list"),
        ("rules: [{id: x, from: [], to: [b]}]", "empty"),
        ("rules: [{id: x, from: [a], to: []}]", "empty"),
        ("rules: [{id: x, from: [a]}]", "missing `to`"),
        ("rules: [{from: [a], to: [b]}]", "missing `id`"),
        ("rules: [{id: no, from: [a], to: [b]}]", "Put it in quotes"),
        ("rules: [{id: x, from: [a], to: [b], allowed: [c]}]", "only works with from"),
        ("rules: [{id: x, from: [a, b], to: [b]}]", "both sides"),
        ("rules: [{id: x, from: '*', to: [b], allowed: [b]}]", "both sides"),
        ("rules: [{id: x, from: [a], to: [b], type_imports: 'no'}]", "allow or forbid"),
        ("rules: [{id: x, from: [a], to: [b], except: [{from: a}]}]", r"except\[0\]: missing `to`"),
        ("rules: [{id: x, from: [a], to: [b], mode: warn}]", "mode: expected advise or block"),
        ("rules: [{id: x, from: [a], to: [b], mode: []}]", "mode: expected advise or block"),
        ("rules: [{id: x, layers: [a]}]", "at least two"),
        ("rules: [{id: x, layers: [a, b, a]}]", "more than once"),
        ("rules: [{id: x, layers: [a, b], from: [a]}]", "unknown key 'from'"),
        ("rules: {id: x}", "expected a list of rules"),
        ("rules: [x]", "expected a mapping"),
        ("rules: []\nextra: 1", "unknown key 'extra'"),
        ("rules: []\nexclude: x", "expected a list"),
        ("rules: []\nrules: []", "appears twice"),
        ("rules: !!python/object/apply:os.getcwd []", "not valid YAML"),
        ("rules: [", "not valid YAML"),
    ],
)
def test_rejects_bad_rules(rules: str, expected: str) -> None:
    with pytest.raises(RuleError, match=expected):
        load(rules)


@pytest.mark.parametrize(
    ("header", "expected"),
    [
        ("version: 2\nmodules: {a: [a]}", "version"),
        ("version: true\nmodules: {a: [a]}", "version"),
        ("modules: {a: [a]}", "missing `version`"),
        ("version: 1", "missing `modules`"),
        ("version: 1\nmodules: {}", "at least one"),
        ("version: 1\nmodules: {a: []}", "modules.a: the list is empty"),
        ("version: 1\nmodules: {a: a/**}", "expected a list"),
        ("version: 1\nmodules: {a: [1]}", "expected text"),
        ("version: 1\nmodules: {'*': [a]}", "reserved"),
        ("version: 1\nmodules: {a: [a], a: [b]}", "appears twice"),
        ("version: 1\nmodules: {a: [a/]}", r"write a/\*\*"),
        ("version: 1\nmodules: {a: [/a]}", "relative"),
        ("version: 1\nmodules: {a: ['a/*.{ts,tsx}']}", "braces"),
        ("version: 1\nmodules: {a: ['a/**.ts']}", "stand alone"),
        ("version: 1\nmodules: {a: ['!a']}", "negated"),
    ],
)
def test_rejects_bad_headers(header: str, expected: str) -> None:
    with pytest.raises(RuleError, match=expected):
        load("rules: []", header + "\n")


@pytest.mark.parametrize("text", ["", "[]", "just text", "[" * 5000, "\x00"])
def test_rejects_other_documents(text: str) -> None:
    with pytest.raises(RuleError):
        load_ruleset(text)
