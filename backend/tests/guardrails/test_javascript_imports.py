import json

import pytest

from app.guardrails.languages.javascript import ADAPTER
from app.guardrails.model import (
    FileFacts,
    ImportKind,
    RawImport,
    ResolutionStatus,
    ResolverContext,
)

EXTERNAL = "external"
UNRESOLVED = "unresolved"


def extract(source: str, extension: str = ".ts") -> list[tuple[str, str]]:
    facts = ADAPTER.extract(extension, source.encode())
    return [(raw.specifier, raw.kind.value) for raw in facts.imports]


def make_resolver(files):
    """``files`` is a list of paths, or path -> text / JSON-able value."""
    items = files if isinstance(files, dict) else dict.fromkeys(files, "")
    contents = {
        path: (value if isinstance(value, str) else json.dumps(value)).encode()
        for path, value in items.items()
    }
    context = ResolverContext(
        frozenset(contents), contents.__getitem__, lambda path: FileFacts()
    )
    return ADAPTER.resolver(context)


def resolve(files, source: str, specifier: str) -> str:
    """The internal target, or the status when there is none."""
    result = make_resolver(files).resolve(source, RawImport(specifier, 1, ""))
    if result.status is ResolutionStatus.INTERNAL:
        assert len(result.targets) == 1
        return result.targets[0]
    assert result.targets == ()
    return result.status.value


# --- Extraction ---


@pytest.mark.parametrize(
    "source",
    [
        'import a from "x";',
        'import "x";',
        'import { type A, b } from "x";',
        'import D, { type A } from "x";',
        'import type from "x";',
        'import { type as b } from "x";',
        'export * from "x";',
        'export * as ns from "x";',
        'export { a } from "x";',
        'const a = require("x");',
        'import a = require("x");',
        'const a = await import("x");',
        'import("x").then((m) => m.default);',
        "import(/* webpackChunkName: 'n' */ `x`);",
        'const L = lazy(() => import("x"));',
    ],
)
def test_runtime_imports(source):
    assert extract(source) == [("x", "runtime")]


@pytest.mark.parametrize(
    "source",
    [
        'import type A from "x";',
        'import type { A } from "x";',
        'import { type A, type B } from "x";',
        'export type { A } from "x";',
        'export type * from "x";',
        'export { type A } from "x";',
        'import type a = require("x");',
        'let a: import("x").A;',
        'let a: import("x").A<string> = b;',
        'type A = Array<import("x").B>;',
        'type A = typeof import("x");',
        'const a = await load<typeof import("x")>();',
        'const a = b as import("x").B;',
        'function f(a: import("x").B): void {}',
        'declare module "m" { import a from "x"; }',
    ],
)
def test_type_only_imports(source):
    assert extract(source) == [("x", "type_only")]


@pytest.mark.parametrize(
    "source",
    [
        "require(name);",
        "import(`./${name}`);",
        'require("./" + name);',
        "export const a = 1;",
        '// import a from "x"',
        "const s = 'import a from \"x\"';",
        'foo.require("x");',
        'require.resolve("x");',
    ],
)
def test_ignored(source):
    assert extract(source) == []


@pytest.mark.parametrize(
    "source",
    [
        'import { T } from "x"; const a = (b: T): T => b;',
        'import T from "x"; let a: Promise<T[]>;',
        'import { B as T } from "x"; class A extends C<T> implements T {}',
        'import * as ns from "x"; let a: ns.T; let b: ns.x.T; let c: typeof ns.y;',
        'import { T } from "x"; interface A extends T { a: T; T: string }',
        'import { T } from "x"; type A = { [K in T]: `${T}` } | keyof typeof T;',
        'import { T } from "x"; const a = b as T; const c = d satisfies T;',
        'import { T } from "x"; f<T>(); // T\nconst a = { T: "T" }; a.T();',
        'import { T, U } from "x"; type A = T | U;',
        'import { T, type U } from "x"; type A = T;',
        'import { T } from "x"; export type A = T;',
        'import { T } from "x"; class A { constructor(private a: T) {} }',
        'import { T } from "x"; @D() class A implements T { a = f<T>(); }',
        'import { T } from "x"; @D class A {} class B { a: T; }',
    ],
)
def test_imports_used_only_as_types_are_erased(source):
    assert extract(source) == [("x", "type_only")]
    assert extract(source, ".js")[0] == ("x", "runtime")


@pytest.mark.parametrize(
    "source",
    [
        'import { T } from "x";',
        'import {} from "x"; let a: T;',
        'import T = require("x"); let a: T;',
        'import { T } from "x"; let a: T = new T();',
        'import { T } from "x"; let a: T; const b = { T };',
        'import { T } from "x"; let a: T; export { T };',
        'import { T } from "x"; let a: T; export default T;',
        'import { T } from "x"; class A extends T { a: T; }',
        'import { T } from "x"; class A extends T<string> {}',
        'import { T } from "x"; let a: T; @T() class B {}',
        'import { T } from "x"; let a: T; const b = typeof T;',
        'import { T } from "x"; let a: T; import B = T.C;',
        'import { T } from "x"; let a: T; enum E { A = T }',
        'import { T } from "x"; let a: T; a instanceof T;',
        'import { T } from "x"; let a: T; `${T}`;',
        'import { T } from "x"; let a: T; class B { [T]: string }',
        'import { T, U } from "x"; let a: T = U;',
        'import { T, U } from "x"; let a: T;',
        'import T, * as ns from "x"; let a: ns.T;',
        'import { T } from "x"; let a: ns.T; type B = { T: string };',
        'import { T } from "x"; function f<T>(a: T) {}',
        'import { T } from "x"; let a: T; const = ;',
        'import { T } from "x"; @D() class A { constructor(a: T) {} }',
        'import { T } from "x"; @D() export class A { a: Promise<T>; }',
        'import { T } from "x"; export @D class A { f(): T {} }',
        'import { T } from "x"; class A { @D() a: T; }',
        'import { T } from "x"; class A { constructor(@D() a: T) {} }',
        'import * as ns from "x"; @D() class A { a: ns.T; }',
    ],
)
def test_imports_that_may_have_a_value_use_stay_runtime(source):
    assert extract(source) == [("x", "runtime")]


def test_jsx_counts_as_a_value_use():
    def kinds(source):
        return [kind for _, kind in extract(source, ".tsx")]

    assert kinds('import { T } from "x"; let a: T; <T />;') == ["runtime"]
    assert kinds('import * as T from "x"; let a: T.B; <T.C></T.C>;') == ["runtime"]
    assert kinds('import { T } from "x"; let a: T; <b c={d}>T</b>;') == ["type_only"]
    # Compiled JSX calls React without the source saying so.
    assert kinds('import React from "x"; let a: React.FC; <b />;') == ["runtime"]
    assert kinds('/** @jsx T */ import T from "x"; let a: T; <b />;') == ["runtime"]


def test_order_line_and_statement():
    source = b'import {\n  a,\n  b,\n} from "x";\n\nconst c = require("y");\n'
    first, second = ADAPTER.extract(".js", source).imports
    assert (first.line, first.statement) == (1, 'import { a, b, } from "x";')
    assert (second.line, second.statement) == (6, 'require("y")')


def test_jsx_tsx_and_flow():
    assert extract('import a from "x"; const b = <A b={1} />;', ".tsx")[0][0] == "x"
    assert extract('import a from "x"; const b = <A b={1} />;', ".jsx")[0][0] == "x"
    flow = 'import type { A } from "x"; import { b } from "y"; (a: A);'
    assert extract(flow, ".js") == [("x", "type_only"), ("y", "runtime")]


def test_tolerates_broken_input():
    facts = ADAPTER.extract(".ts", b'import a from "x";\n// \xff\xfe\nconst = {{{')
    assert facts.imports[0].specifier == "x"
    assert ADAPTER.extract(".js", b"") == FileFacts()


def test_generated():
    assert ADAPTER.extract(".ts", b"/** @generated */\nlet a;").generated
    assert ADAPTER.extract(".js", b"// x\n// DO NOT EDIT\nlet a;").generated
    assert not ADAPTER.extract(".ts", b"let a;\n// @generated").generated
    assert not ADAPTER.extract(".ts", b"// not-@generated\nlet a;").generated


# --- Relative ---


@pytest.mark.parametrize(
    ("files", "specifier", "expected"),
    [
        (["src/b.ts", "src/b.js"], "./b", "src/b.ts"),
        (["src/b.tsx", "src/b/index.ts"], "./b", "src/b.tsx"),
        (["src/b.ts", "src/b/index.ts"], "./b/", "src/b/index.ts"),
        (["src/b.ts"], "./b.js", "src/b.ts"),
        (["src/b.tsx"], "./b.jsx", "src/b.tsx"),
        (["src/b.mts"], "./b.mjs", "src/b.mts"),
        (["src/b.d.ts"], "./b", "src/b.d.ts"),
        (["src/b.test.ts"], "./b.test", "src/b.test.ts"),
        (["index.ts"], "..", "index.ts"),
        (["src/index.ts"], ".", "src/index.ts"),
        (["src/b.css"], "./b.css", "src/b.css"),
        (["src/b.svg"], "./b.svg?raw", "src/b.svg"),
        ([], "./b.css", UNRESOLVED),
        ([], "./b", UNRESOLVED),
        (["b.ts"], "../../b", UNRESOLVED),
        (["src/b.txt"], "raw-loader!./b.txt", UNRESOLVED),
        (["b.ts"], "/b", UNRESOLVED),
        (["src/B.ts"], "./b", UNRESOLVED),
    ],
)
def test_relative(files, specifier, expected):
    assert resolve(["src/a.ts", *files], "src/a.ts", specifier) == expected


# --- Bare names ---


@pytest.mark.parametrize(
    ("specifier", "expected"),
    [
        ("react", EXTERNAL),
        ("@scope/lib/deep", EXTERNAL),
        ("node:fs", EXTERNAL),
        ("fs/promises", EXTERNAL),
        ("https://esm.sh/x", EXTERNAL),
        ("@/x", UNRESOLVED),
        ("~/x", UNRESOLVED),
        ("$lib/x", UNRESOLVED),
        ("#x", UNRESOLVED),
        ("virtual:x", UNRESOLVED),
        ("src/b", UNRESOLVED),  # the file exists, but nothing says it is an alias
    ],
)
def test_bare(specifier, expected):
    assert resolve(["src/a.ts", "src/b.ts"], "src/a.ts", specifier) == expected


# --- tsconfig ---


def tsconfig(paths=None, base_url=None, **other):
    options = {"paths": paths, "baseUrl": base_url}
    options = {key: value for key, value in options.items() if value is not None}
    return {"compilerOptions": options, **other}


def test_paths_with_comments_and_trailing_commas():
    config = """{
      // aliases, see "https://example.com"
      "compilerOptions": { "paths": { "@/*": ["./src/*"], /* x */ }, },
    }"""
    files = {"tsconfig.json": config, "src/b.ts": "", "src/a.ts": ""}
    assert resolve(files, "src/a.ts", "@/b") == "src/b.ts"
    assert resolve(files, "src/a.ts", "@/missing") == UNRESOLVED


def test_path_priority_and_fallbacks():
    paths = {
        "*": ["any/*"],
        "@app/*": ["gen/*", "app/*"],
        "@app/ui/*": ["ui/*"],
        "@app/exact": ["exact.ts"],
    }
    files = {"tsconfig.json": tsconfig(paths, ".")}
    files |= dict.fromkeys(
        ["any/z.ts", "app/x.ts", "app/ui/x.ts", "ui/x.ts", "exact.ts"], ""
    )
    assert resolve(files, "a.ts", "@app/x") == "app/x.ts"
    assert resolve(files, "a.ts", "@app/ui/x") == "ui/x.ts"
    assert resolve(files, "a.ts", "@app/exact") == "exact.ts"
    assert resolve(files, "a.ts", "z") == "any/z.ts"
    assert resolve(files, "a.ts", "react") == EXTERNAL
    assert resolve(files, "a.ts", "@app/none") == UNRESOLVED


def test_alias_into_node_modules_is_external():
    files = {"tsconfig.json": tsconfig({"react": ["./node_modules/react"]})}
    assert resolve(files, "a.ts", "react") == EXTERNAL


def test_extends_chain_resolves_from_the_declaring_file():
    files = {
        "tsconfig.options.json": tsconfig({"@lib/*": ["libs/*/src"]}),
        "configs/mid.json": {"extends": "../tsconfig.options"},
        "apps/web/tsconfig.json": {"extends": ["../../configs/mid.json"]},
        "libs/x/src/index.ts": "",
    }
    assert resolve(files, "apps/web/a.ts", "@lib/x") == "libs/x/src/index.ts"


def test_extends_array_last_wins_and_child_base_url_moves_paths():
    files = {
        "one.json": tsconfig({"@/*": ["one/*"]}),
        "two.json": tsconfig({"@/*": ["two/*"]}),
        "app/tsconfig.json": tsconfig(
            base_url="src", extends=["../one.json", "../two.json"]
        ),
        "app/src/two/x.ts": "",
        "two/x.ts": "",
    }
    assert resolve(files, "app/a.ts", "@/x") == "app/src/two/x.ts"


def test_extends_cycle_and_config_dir():
    files = {
        "tsconfig.json": {"extends": "./b.json"},
        "b.json": tsconfig({"@/*": ["${configDir}/src/*"]}, extends="./tsconfig.json"),
        "src/x.ts": "",
    }
    assert resolve(files, "a.ts", "@/x") == "src/x.ts"


def test_missing_relative_extends_makes_names_uncertain():
    files = {
        "tsconfig.json": {"extends": "./.nuxt/tsconfig.json"},
        "package.json": {"dependencies": {"vue": "^3.0.0"}},
    }
    assert resolve(files, "a.ts", "vue") == EXTERNAL
    assert resolve(files, "a.ts", "shared/x") == UNRESOLVED


def test_nearest_config_wins_and_uninherited_alias_is_unresolved():
    files = {
        "tsconfig.json": tsconfig({"@lib/*": ["lib/*"]}),
        "app/tsconfig.json": tsconfig(),
        "lib/x.ts": "",
    }
    assert resolve(files, "b.ts", "@lib/x") == "lib/x.ts"
    assert resolve(files, "app/a.ts", "@lib/x") == UNRESOLVED


def test_solution_config_references():
    files = {
        "tsconfig.json": {"files": [], "references": [{"path": "./tsconfig.app.json"}]},
        "tsconfig.app.json": tsconfig({"@/*": ["./src/*"]}),
        "src/x.ts": "",
        "other/x.ts": "",
    }
    assert resolve(files, "src/a.ts", "@/x") == "src/x.ts"
    files["tsconfig.json"]["references"].append({"path": "./tsconfig.node.json"})
    files["tsconfig.node.json"] = tsconfig({"@/*": ["./other/*"]})
    assert resolve(files, "src/a.ts", "@/x") == UNRESOLVED


def test_base_url():
    files = {
        "jsconfig.json": tsconfig(base_url="src"),
        "package.json": {"dependencies": {"config": "1.0.0"}},
        "src/util/x.js": "",
        "src/config/index.js": "",
        "src/path/index.js": "",
    }
    assert resolve(files, "src/a.js", "util/x") == UNRESOLVED  # Node's own `util`
    assert resolve(files, "src/a.js", "config") == UNRESOLVED  # also a dependency
    assert resolve(files, "src/a.js", "path") == UNRESOLVED
    files["src/helpers/x.js"] = ""
    assert resolve(files, "src/a.js", "helpers/x") == "src/helpers/x.js"


# --- Workspaces ---


def workspace(manifest, *paths, **extra):
    files = {
        "package.json": {"name": "root", "workspaces": ["packages/*"]},
        "packages/ui/package.json": {"name": "@acme/ui", **manifest},
        "packages/app/package.json": {"name": "app"},
    }
    return files | dict.fromkeys(paths, "") | extra


APP = "packages/app/src/a.ts"
UI = "packages/ui"


@pytest.mark.parametrize(
    ("manifest", "paths", "specifier", "expected"),
    [
        ({"main": "src/index.ts"}, ["src/index.ts"], "", "src/index.ts"),
        ({"main": "dist/index.js"}, ["src/index.ts"], "", "src/index.ts"),
        ({"main": "dist/cjs/index.cjs"}, ["src/index.ts"], "", "src/index.ts"),
        ({"main": "lib/index.js"}, ["lib/index.js"], "", "lib/index.js"),
        ({}, ["index.js"], "", "index.js"),
        ({"main": "dist/ui.js"}, ["src/index.ts"], "", "package.json"),
        ({"main": "."}, [], "", "package.json"),
        ({}, ["button.ts"], "/button", "button.ts"),
        ({}, ["src/button.ts"], "/dist/button", "src/button.ts"),
        ({}, ["src/button.ts"], "/button", UNRESOLVED),
        (
            {"exports": {".": {"types": "./dist/i.d.ts", "import": "./dist/i.js"}}},
            ["src/i.ts"],
            "",
            "src/i.ts",
        ),
        (
            {"exports": {"./*": {"source": "./src/*.tsx", "default": "./dist/*.js"}}},
            ["src/button.tsx"],
            "/button",
            "src/button.tsx",
        ),
        ({"exports": "./src/main.ts"}, ["src/main.ts"], "", "src/main.ts"),
        ({"exports": {".": "./x.js"}}, ["src/b.ts"], "/b", UNRESOLVED),
    ],
)
def test_workspace_package(manifest, paths, specifier, expected):
    files = workspace(manifest, *(f"{UI}/{path}" for path in paths))
    want = expected if expected == UNRESOLVED else f"{UI}/{expected}"
    assert resolve(files, APP, "@acme/ui" + specifier) == want


def test_duplicate_workspace_names_are_unresolved():
    files = workspace({"main": "i.ts"}, "packages/ui/i.ts")
    files["packages/copy/package.json"] = {"name": "@acme/ui"}
    assert resolve(files, APP, "@acme/ui") == UNRESOLVED


def test_fixture_that_shares_a_dependency_name_is_not_a_target():
    files = workspace({}, "fixtures/react/index.js")
    files["fixtures/react/package.json"] = {"name": "react"}
    assert resolve(files, APP, "react") == UNRESOLVED
    files["packages/app/package.json"]["dependencies"] = {"react": "^19.0.0"}
    assert resolve(files, APP, "react") == EXTERNAL


@pytest.mark.parametrize(
    ("wanted", "linked"),
    [
        ("workspace:^", True),
        ("*", True),
        ("^2.0.0", True),
        ("2.1.0", True),
        ("^1.4.0", False),
        ("2.0.0", False),
        ("npm:other@2", False),
    ],
)
def test_dependency_range_must_match_the_workspace_version(wanted, linked):
    files = workspace({"version": "2.1.0"}, "packages/ui/index.ts")
    files["packages/app/package.json"]["dependencies"] = {"@acme/ui": wanted}
    expected = "packages/ui/index.ts" if linked else UNRESOLVED
    assert resolve(files, APP, "@acme/ui") == expected


def test_project_outside_the_workspace_uses_the_published_package():
    files = workspace({"version": "2.1.0"}, "packages/ui/index.ts")
    files["examples/x/package.json"] = {"dependencies": {"@acme/ui": "^2.0.0"}}
    assert resolve(files, "examples/x/a.ts", "@acme/ui") == UNRESOLVED


def test_pnpm_lerna_and_negated_globs():
    pnpm = "packages:\n  - 'libs/**'\n  - '!**/test/**'\n"
    files = {
        "pnpm-workspace.yaml": pnpm,
        "libs/a/b/package.json": {"name": "b"},
        "libs/a/b/index.ts": "",
        "libs/a/test/c/package.json": {"name": "c"},
        "libs/a/test/c/index.ts": "",
        "lerna.json": {"packages": ["{tools,apps}/*"]},
        "tools/t/package.json": {"name": "t"},
        "tools/t/index.ts": "",
    }
    assert resolve(files, "x.ts", "b") == "libs/a/b/index.ts"
    assert resolve(files, "x.ts", "c") == UNRESOLVED
    assert resolve(files, "x.ts", "t") == "tools/t/index.ts"


def test_alias_to_absent_build_falls_back_to_workspace():
    files = workspace({"main": "dist/index.js"}, "packages/ui/src/index.ts")
    files["tsconfig.json"] = tsconfig({"@acme/ui": ["packages/ui/dist"]})
    assert resolve(files, APP, "@acme/ui") == "packages/ui/src/index.ts"


def test_self_reference_and_package_imports():
    files = {
        "package.json": {
            "name": "lib",
            "exports": {".": "./dist/index.js"},
            "imports": {"#internal/*": "./src/internal/*.js"},
        },
        "src/index.ts": "",
        "src/internal/x.ts": "",
    }
    assert resolve(files, "test/a.ts", "lib") == "src/index.ts"
    assert resolve(files, "src/a.ts", "#internal/x") == "src/internal/x.ts"
    assert resolve(files, "src/a.ts", "#internal/y") == UNRESOLVED


def test_malformed_config_does_not_raise():
    files = {
        "package.json": "[1]",
        "tsconfig.json": "{oops",
        "p/package.json": {"name": ["x"], "exports": 3, "workspaces": 4},
        "p/tsconfig.json": {"compilerOptions": {"paths": {"a": None}}, "extends": 1},
        "pnpm-workspace.yaml": "packages: [",
    }
    assert resolve(files, "a.ts", "x") == UNRESOLVED
    assert resolve(files, "p/a.ts", "a") == UNRESOLVED
    assert resolve(files, "p/a.ts", "zod") == EXTERNAL


def test_results_are_memoised_per_directory():
    resolver = make_resolver(["src/a.ts", "src/b.ts", "src/c.ts"])
    raw = RawImport("./b", 1, "", kind=ImportKind.RUNTIME)
    assert resolver.resolve("src/a.ts", raw) is resolver.resolve("src/c.ts", raw)
