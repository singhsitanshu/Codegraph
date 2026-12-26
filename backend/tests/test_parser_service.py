"""Fault-tolerance tests for batch source parsing."""

import asyncio
from pathlib import Path
from unittest.mock import patch

import pytest
from tree_sitter import Language

from app.parsing.batch_parsing import (
    parse_changed_files,
    parse_changed_files_with_progress,
)
from app.parsing.languages import LANGUAGES, SUPPORTED_EXTENSIONS, LanguageSpec
from app.parsing.parse_results import ParsedSource
from app.parsing.parser import CodeParser


@pytest.fixture(autouse=True)
def deterministic_token_counter():
    """Keep parser tests offline while verifying token totals are propagated."""

    with patch("app.parsing.batch_parsing.count_tokens", return_value=17):
        yield


def _parsed_source(file_path: str) -> ParsedSource:
    return ParsedSource(
        file_path=file_path,
        language="python",
        defined_classes=(),
        functions=(),
        declarations=(),
        unattributed_calls=(),
        outgoing_calls=(),
        source_text="",
    )


def test_supported_extension_mapping_covers_all_requested_languages() -> None:
    assert SUPPORTED_EXTENSIONS == {
        ".py": "python",
        ".js": "javascript",
        ".jsx": "javascript",
        ".ts": "typescript",
        ".tsx": "tsx",
        ".go": "go",
        ".java": "java",
    }


@pytest.mark.parametrize("spec", LANGUAGES, ids=lambda spec: spec.name)
def test_language_spec_node_types_exist_in_its_grammar(spec: LanguageSpec) -> None:
    language = Language(spec.grammar())
    node_types = (
        spec.scope_node_types
        | spec.call_node_types
        | spec.anonymous_function_node_types
        | spec.assigned_function_node_types
        | spec.receiver_method_node_types
        | spec.local_scope_node_types
        | spec.class_body_node_types
        | spec.variable_scope_node_types
        | spec.variable_statement_node_types
        | spec.variable_pattern_node_types
        | spec.variable_group_node_types
    )

    assert node_types == {
        node_type
        for node_type in node_types
        if language.id_for_node_kind(node_type, True)
    }


# One sample per LANGUAGES entry, all expressing the same program: a type Client
# whose method send(value) calls api.call() and helper(), and calls hidden()
# inside an anonymous function.
LANGUAGE_SAMPLES = {
    "python": """
class Client:
    def send(self, value):
        api.call()
        helper()
        return lambda: hidden()
""",
    "javascript": """
class Client {
  send(value) { api.call(); helper(); return () => hidden(); }
}
""",
    "typescript": """
class Client {
  send(value: string): unknown { api.call(); helper(); return () => hidden(); }
}
""",
    "tsx": """
class Client {
  send(value: string): unknown { api.call(); helper(); return () => <p>{hidden()}</p>; }
}
""",
    "go": """
package demo
type Client struct{}
func (c *Client) Send(value string) {
	api.call()
	helper()
	run := func() { hidden() }
}
""",
    "java": """
class Client {
  void send(String value) { api.call(); helper(); Runnable run = () -> hidden(); }
}
""",
}


@pytest.mark.parametrize("spec", LANGUAGES, ids=lambda spec: spec.name)
def test_every_language_meets_the_parser_contract(spec: LanguageSpec) -> None:
    assert spec.name in LANGUAGE_SAMPLES, f"Add a {spec.name} sample"
    source = LANGUAGE_SAMPLES[spec.name].encode()

    for extension in spec.extensions:
        result = asyncio.run(CodeParser().parse_file(f"client{extension}", source))

        assert result.language == spec.name
        assert result.defined_classes == ("Client",)
        assert result.declarations == ()
        [send] = result.functions
        assert send.qualified_name.lower() == "client.send"
        assert "value" in (send.signature or "")
        assert send.raw_code.encode() in source
        assert [call.syntax for call in send.calls] == ["api.call", "helper"]
        assert [call.name for call in result.unattributed_calls] == ["hidden"]
        assert result.outgoing_calls == ("call", "helper", "hidden")


@pytest.mark.parametrize(
    ("extension", "source", "qualified_name"),
    [
        (".py", "def outer():\n    {}\n", "outer"),
        (".js", "function outer() {{ {}; }}", "outer"),
        (".ts", "function outer(): void {{ {}; }}", "outer"),
        (".go", "package demo\nfunc outer() {{ {} }}", "outer"),
        (".java", "class Client {{ void outer() {{ {}; }} }}", "Client.outer"),
    ],
)
def test_deeply_nested_calls_keep_their_owner(
    extension: str, source: str, qualified_name: str
) -> None:
    depth = 320
    expression = "wrap(" * depth + "leaf()" + ")" * depth

    result = asyncio.run(
        CodeParser().parse_file(f"module{extension}", source.format(expression).encode())
    )

    [outer] = result.functions
    assert outer.qualified_name == qualified_name
    assert tuple(call.name for call in outer.calls) == ("wrap",) * depth + ("leaf",)
    assert result.unattributed_calls == ()


@pytest.mark.parametrize(
    ("extension", "source", "owned", "unattributed"),
    [
        (
            ".py",
            """
module_call()
class Client:
    @method_decorator()
    def run(self):
        @nested_decorator()
        def nested(value=default_value()):
            nested_body()
        invoke(lambda: hidden())
        after()
""",
            [
                ("Client.run", ["nested_decorator", "default_value", "invoke", "after"]),
                ("Client.run.nested", ["nested_body"]),
            ],
            ["module_call", "method_decorator", "hidden"],
        ),
        (
            ".js",
            """
moduleCall();
class Client {
  run() {
    function nested(value = defaultValue()) { nestedBody(); }
    const assigned = () => assignedBody();
    const factory = () => () => hidden();
    invoke(() => callback());
    after();
  }
}
""",
            [
                ("Client.run", ["defaultValue", "invoke", "after"]),
                ("Client.run.nested", ["nestedBody"]),
                ("Client.run.assigned", ["assignedBody"]),
                ("Client.run.factory", []),
            ],
            ["moduleCall", "hidden", "callback"],
        ),
        (
            ".ts",
            """
moduleCall();
class Client {
  @decorate()
  run(): void {
    const assigned = (): void => {
      function nested(): void { nestedBody(); }
      assignedBody();
    };
    invoke(() => hidden());
    after();
  }
}
""",
            [
                ("Client.run", ["invoke", "after"]),
                ("Client.run.assigned", ["assignedBody"]),
                ("Client.run.assigned.nested", ["nestedBody"]),
            ],
            ["moduleCall", "decorate", "hidden"],
        ),
        (
            ".go",
            """
package demo
var initial = moduleCall()
type Client struct{}
func (c *Client) Run() {
    invoke(func() {
        hidden()
        invokeNested(func() { nestedHidden() })
    })
    after()
}
func top() { topBody() }
""",
            [("Client.Run", ["invoke", "after"]), ("top", ["topBody"])],
            ["moduleCall", "hidden", "invokeNested", "nestedHidden"],
        ),
        (
            ".java",
            """
class Client {
  static int initial = moduleCall();
  void run() {
    invoke(() -> {
      hidden();
      class Local { void nested() { nestedBody(); } }
    });
    after();
  }
}
""",
            [("Client.run", ["invoke", "after"]), ("Client.run.Local.nested", ["nestedBody"])],
            ["moduleCall", "hidden"],
        ),
    ],
)
def test_call_owners_respect_lexical_body_boundaries(
    extension: str,
    source: str,
    owned: list[tuple[str, list[str]]],
    unattributed: list[str],
) -> None:
    result = asyncio.run(CodeParser().parse_file(f"module{extension}", source.encode()))

    assert [
        (function.qualified_name, [call.name for call in function.calls])
        for function in result.functions
    ] == owned
    assert [call.name for call in result.unattributed_calls] == unattributed


@pytest.mark.parametrize(
    ("file_path", "source", "functions", "calls", "classes"),
    [
        (
            "module.py",
            b"class Client:\n"
            b"    def send(self):\n"
            b"        api.call()\n"
            b"def top():\n"
            b"    send()\n",
            ["send", "top"],
            ["call", "send"],
            ["Client"],
        ),
        (
            "module.js",
            b"class Client { send() { api.call() } }\n"
            b"const build = () => send();\n"
            b"function top() { build(); }\n",
            ["send", "build", "top"],
            ["call", "send", "build"],
            ["Client"],
        ),
        (
            "component.jsx",
            b"const Button = () => <button />;\n"
            b"function render() { mount(Button()); }\n",
            ["Button", "render"],
            ["mount", "Button"],
            [],
        ),
        (
            "module.ts",
            b"abstract class Client { send(): void { api.call(); } }\n"
            b"const build = (): void => send();\n"
            b"function top(): void { build(); }\n",
            ["send", "build", "top"],
            ["call", "send", "build"],
            ["Client"],
        ),
        (
            "component.tsx",
            b"const Panel = (): JSX.Element => <div />;\n"
            b"function render(): void { mount(Panel()); }\n",
            ["Panel", "render"],
            ["mount", "Panel"],
            [],
        ),
        (
            "module.go",
            b"package demo\n"
            b"type Client struct{}\n"
            b"func Top() { helper(); api.Call() }\n"
            b"func (c *Client) Send() { Top() }\n",
            ["Top", "Send"],
            ["helper", "Call", "Top"],
            ["Client"],
        ),
        (
            "Client.java",
            b"package demo;\n"
            b"class Client {\n"
            b"  Client() { initialize(); }\n"
            b"  void send() { api.call(); helper(); }\n"
            b"}\n",
            ["Client", "send"],
            ["initialize", "call", "helper"],
            ["Client"],
        ),
    ],
)
def test_code_parser_normalizes_supported_languages(
    file_path: str,
    source: bytes,
    functions: list[str],
    calls: list[str],
    classes: list[str],
) -> None:
    async def parse():
        return await CodeParser().parse_file(file_path, source)

    result = asyncio.run(parse())

    assert result.file_path == file_path
    assert result.language == SUPPORTED_EXTENSIONS[Path(file_path).suffix]
    assert result.defined_classes == tuple(classes)
    assert result.outgoing_calls == tuple(calls)
    assert [function.name for function in result.functions] == functions
    assert result.declarations == ()
    assert all(
        function.name in function.raw_code for function in result.functions
    )


def test_code_parser_extracts_exact_function_source() -> None:
    source = (
        b"def first(value):\n"
        b"    return value + 1\n\n"
        b"def second():\n"
        b"    return first(2)\n"
    )

    result = asyncio.run(CodeParser().parse_file("module.py", source))

    assert [(function.name, function.raw_code) for function in result.functions] == [
        ("first", "def first(value):\n    return value + 1"),
        ("second", "def second():\n    return first(2)"),
    ]


@pytest.mark.parametrize(
    "file_error",
    [
        RuntimeError("Tree-sitter failure"),
        UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid byte"),
    ],
)
def test_parse_changed_files_skips_one_parser_failure(
    tmp_path: Path,
    file_error: Exception,
) -> None:
    """A parser failure must not discard other files in the same batch."""

    good_file = tmp_path / "good.py"
    bad_file = tmp_path / "bad.py"
    good_file.write_bytes(b"def good():\n    return 1\n")
    bad_file.write_bytes(b"def bad():\n    return 2\n")

    good_result = _parsed_source(str(good_file))

    async def parse_file(
        _parser: CodeParser,
        file_path: str,
        _source_code: bytes,
    ) -> ParsedSource:
        if file_path == str(bad_file):
            raise file_error
        return good_result

    with patch.object(CodeParser, "parse_file", new=parse_file):
        batch = asyncio.run(
            parse_changed_files([str(good_file), str(bad_file)])
        )

    assert batch.files == [good_result]
    assert batch.source_tokens == 34


def test_failed_parse_still_contributes_to_repository_token_baseline(
    tmp_path: Path,
) -> None:
    good_file = tmp_path / "good.py"
    bad_file = tmp_path / "bad.py"
    good_file.write_bytes(b"def good():\n    return 1\n")
    bad_file.write_bytes(b"def bad():\n    return 2\n")

    async def parse_file(
        _parser: CodeParser,
        file_path: str,
        _source_code: bytes,
    ) -> ParsedSource:
        if file_path == str(bad_file):
            raise RuntimeError("Tree-sitter failure")
        return _parsed_source(file_path)

    async def collect_progress():
        return [
            update
            async for update in parse_changed_files_with_progress(
                [str(good_file), str(bad_file)]
            )
        ]

    with patch.object(CodeParser, "parse_file", new=parse_file):
        updates = asyncio.run(collect_progress())

    assert sum(update.source_tokens for update in updates) == 34
    assert sum(update.result is not None for update in updates) == 1


def test_parse_changed_files_skips_unreadable_file(tmp_path: Path) -> None:
    """A file read failure must not abort parsing of readable neighbors."""

    missing_file = tmp_path / "missing.py"
    good_file = tmp_path / "good.py"
    good_file.write_bytes(b"def good():\n    return 1\n")

    batch = asyncio.run(
        parse_changed_files([str(missing_file), str(good_file)])
    )

    assert len(batch.files) == 1
    assert batch.files[0].file_path == str(good_file)
    assert [function.name for function in batch.files[0].functions] == ["good"]
    assert batch.source_tokens == 17


def test_parse_progress_advances_for_every_file(tmp_path: Path) -> None:
    """Skipped files still count toward deterministic batch progress."""

    missing_file = tmp_path / "missing.py"
    good_file = tmp_path / "good.py"
    good_file.write_bytes(b"def good():\n    return 1\n")

    async def collect_progress():
        return [
            update
            async for update in parse_changed_files_with_progress(
                [str(missing_file), str(good_file)]
            )
        ]

    updates = asyncio.run(collect_progress())

    assert [update.processed for update in updates] == [1, 2]
    assert all(update.total == 2 for update in updates)
    assert sum(update.result is not None for update in updates) == 1
    assert sum(update.source_tokens for update in updates) == 17
    successful_update = next(
        update for update in updates if update.result is not None
    )
    assert successful_update.source_tokens == 17
    failed_update = next(update for update in updates if update.result is None)
    assert failed_update.source_tokens == 0


@pytest.mark.parametrize(
    ("extension", "code", "constants", "attributes"),
    [
        (
            "py",
            "if ready:\n    a = b = 1\n"
            "try:\n    x, y = pair\nexcept Error:\n    x = 0\n"
            "class C:\n    with context():\n        salt: str\n"
            "    def method(self):\n        hidden = 0\n"
            "        class Nested:\n            local = 1\n",
            ["a", "b", "x", "y", "x"],
            ["C.salt"],
        ),
        (
            "js",
            "export const x = 1, y = 2; var {key: a, b = 0, ...rest} = obj; "
            "let run = () => { const hidden = 2; }; "
            "class C { static #salt = 'abc'; [Symbol.iterator] = run; }",
            ["x", "y", "a", "b", "rest"],
            ["C.#salt", "C.[computed]"],
        ),
        (
            "tsx",
            "export let url: string = '/'; const render = () => <div/>; "
            "class C { readonly salt: string = 'abc'; }",
            ["url"],
            ["C.salt"],
        ),
        (
            "ts",
            "export enum Color { Red = 2, Blue } declare const token: string; "
            "function f() { enum Hidden { Value } }",
            ["token"],
            ["Color.Red", "Color.Blue"],
        ),
        (
            "java",
            "interface I { int N = 1; } enum Color { RED, BLUE; } "
            "class C { static int x, y; void f() { class Local { int hidden; } } }",
            [],
            ["I.N", "Color.RED", "Color.BLUE", "C.x", "C.y"],
        ),
        (
            "go",
            "package demo\nconst (\n _ = iota\n Red\n Blue\n)\nvar x, y int\n"
            "type C struct { X, Y int; *pkg.Base; _ int }\n"
            "func f() { const hidden = 1; type Local struct { Hidden int } }\n",
            ["Red", "Blue", "x", "y"],
            ["C.X", "C.Y", "C.Base"],
        ),
    ],
)
def test_variable_bindings_and_exact_spans(extension, code, constants, attributes):
    source = code.encode()
    parsed = asyncio.run(CodeParser().parse_file(f"sample.{extension}", source))
    assert [v.qualified_name for v in parsed.variables if v.kind == "constant"] == constants
    assert [
        v.qualified_name for v in parsed.variables if v.kind == "class attribute"
    ] == attributes
    lines = source.splitlines(keepends=True)
    for variable in parsed.variables:
        start = sum(map(len, lines[:variable.start_line - 1])) + variable.start_column
        end = sum(map(len, lines[:variable.end_line - 1])) + variable.end_column
        assert source[start:end].decode() == variable.raw_code
        assert variable.name == "[computed]" or variable.name in variable.raw_code


@pytest.mark.parametrize(
    ("extension", "prefix", "statement"),
    [
        ("py", "", "A = B = 3"),
        ("js", "export ", "const A = 1, B = 2;"),
        ("java", "class C { ", "int A = 1, B = 2;"),
        ("go", "package demo\n", "const (\n A = iota\n B\n)"),
        ("go", "package demo\n", "const (\n A = 42\n B\n)"),
    ],
)
def test_multi_name_statements_keep_the_value_context(extension, prefix, statement):
    code = prefix + statement + (" }" if extension == "java" else "\n")
    parsed = asyncio.run(CodeParser().parse_file(f"sample.{extension}", code.encode()))
    assert [(v.name, v.raw_code) for v in parsed.variables] == [
        ("A", statement),
        ("B", statement),
    ]


def test_go_const_specs_keep_every_non_blank_name():
    group = "const (\n _, d = iota, 1\n e, f\n)"
    code = f"package demo\nconst a, b = 1, 2\nconst _, c = 3, 4\n{group}\n"
    parsed = asyncio.run(CodeParser().parse_file("sample.go", code.encode()))
    assert [(v.name, v.raw_code) for v in parsed.variables] == [
        ("a", "a, b = 1, 2"),
        ("b", "a, b = 1, 2"),
        ("c", "_, c = 3, 4"),
        ("d", group), ("e", group), ("f", group),
    ]


@pytest.mark.parametrize("extension", ["js", "ts", "tsx"])
def test_computed_names_hide_expressions_and_var_uses_function_scope(extension):
    code = b"""
if (ready) { var visible = 1; let local = 2; const hidden = 3; }
function f() { if (ready) { var inside = 4; } }
class C {
    [compute("secret")] = 5;
    ["field"] = 6;
    static { var local = 7; }
}
"""
    parsed = asyncio.run(CodeParser().parse_file(f"sample.{extension}", code))
    assert [(v.qualified_name, v.raw_code) for v in parsed.variables] == [
        ("visible", "var visible = 1;"),
        ("C.[computed]", '[compute("secret")] = 5'),
        ("C.field", '["field"] = 6'),
    ]


def test_constructor_properties_and_enum_source_context():
    code = b"""
class C {
    constructor(public readonly value: string, private id?: number, readonly x = 1, plain = 2) {
        var hidden = 3;
    }
}
enum E {A=2,B,C=7}
"""
    parsed = asyncio.run(CodeParser().parse_file("sample.ts", code))
    assert all(v.kind == "class attribute" for v in parsed.variables)
    assert [(v.qualified_name, v.raw_code) for v in parsed.variables] == [
        ("C.value", "public readonly value: string"),
        ("C.id", "private id?: number"),
        ("C.x", "readonly x = 1"),
        ("E.A", "A=2"),
        ("E.B", "enum E {A=2,B,C=7}"),
        ("E.C", "C=7"),
    ]
