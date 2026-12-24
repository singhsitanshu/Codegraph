"""Which definition a call is linked to, rule by rule and language by language."""

import asyncio
import time

import pytest

from app.ingestion.graph_records import extract_graph_records, resolve_calls
from app.parsing.parse_results import IdentifiedFile
from app.parsing.parser import CodeParser
from app.parsing.source_identity import identify_parsed_source
from app.parsing.symbols.records import decode_symbols, encode_symbols


REPO = "owner/repository"
PARSER = CodeParser()

Sources = dict[str, str]


def _identify(sources: Sources) -> list[IdentifiedFile]:
    async def parse_all() -> list[IdentifiedFile]:
        return [
            identify_parsed_source(
                await PARSER.parse_file(path, source.encode()),
                repository=REPO,
                file_path=path,
            )
            for path, source in sources.items()
        ]

    return asyncio.run(parse_all())


def _resolve(sources: Sources, changed: str | None = None):
    """Resolve every call, or like a push only those of ``changed``."""

    files, functions, calls = extract_graph_records(_identify(sources), REPO)
    callers = functions
    if changed is not None:
        callers = [function for function in functions if function["file_path"] == changed]
        for file in files:
            if file["path"] != changed:
                file["symbols"] = decode_symbols(encode_symbols(file["symbols"]))
    return functions, resolve_calls(callers, calls, functions, files, REPO)


def _links(sources: Sources, changed: str | None = None) -> set[tuple[str, str, str]]:
    """Return (caller, target, evidence), with targets as ``path:qualified_name``."""

    functions, (internal, _, _) = _resolve(sources, changed)
    by_id = {function["entity_id"]: function for function in functions}
    return {
        (
            by_id[call["caller_id"]]["qualified_name"],
            f"{by_id[call['target_id']]['file_path']}:{by_id[call['target_id']]['qualified_name']}",
            call["resolution"],
        )
        for call in internal
    }


def _targets(sources: Sources, caller: str) -> set[str]:
    """Return what ``caller`` is linked to, after checking an incremental update."""

    full = _links(sources)
    incremental = set().union(*(_links(sources, changed=path) for path in sources))
    assert incremental == full
    return {target for name, target, _ in full if name == caller}


# The four guesses that made the graph unreliable.


def test_method_on_an_unknown_object_is_not_a_same_named_helper() -> None:
    sources = {
        "db.py": "def read(session):\n    session.run()\n    made = open()\n    made.run()\n",
        "tests/test_db.py": "def run():\n    pass\n\ndef outer(obj):\n    obj.run()\n",
    }

    assert _links(sources) == set()


def test_builtin_string_method_is_not_a_function_in_another_language() -> None:
    sources = {
        "ui/url.js": 'export function clean(value) { return "x".replace(value, ""); }\n',
        "store.py": "def outer():\n    def replace():\n        pass\n    replace()\n",
    }

    assert _links(sources) == {("outer", "store.py:outer.replace", "lexical_scope")}


def test_nested_function_cannot_be_called_from_another_file() -> None:
    sources = {
        "writer.py": (
            "class Writer:\n"
            "    def _write(self):\n"
            "        def execute():\n"
            "            pass\n"
            "        return execute\n"
        ),
        "cache.py": "from writer import execute\ndef read(cursor):\n    cursor.execute()\n    execute()\n",
    }

    assert _links(sources) == set()


def test_standard_library_method_is_not_a_nested_function() -> None:
    sources = {
        "paths.py": "from pathlib import Path\ndef find(name):\n    return Path(name).resolve()\n",
        "calls.py": "def link():\n    def resolve():\n        pass\n    resolve()\n",
    }

    assert _links(sources) == {("link", "calls.py:link.resolve", "lexical_scope")}


# Python


def test_python_imports_in_every_spelling() -> None:
    sources = {
        "app/__init__.py": "",
        "app/tools/__init__.py": "",
        "app/tools/text.py": "def clean():\n    pass\ndef trim():\n    pass\n",
        "app/tools/paths.py": (
            "from .text import clean\n"
            "from ..tools import text as t\n"
            "def one():\n    clean()\ndef two():\n    t.trim()\n"
        ),
        "app/main.py": (
            "import app.tools.text\n"
            "import app.tools.text as tt\n"
            "from app.tools.text import clean as scrub\n"
            "from app.tools import text\n"
            "def dotted():\n    app.tools.text.clean()\n"
            "def aliased():\n    tt.clean()\n"
            "def renamed():\n    scrub()\n"
            "def module():\n    text.clean()\n"
            "def local():\n    from app.tools.text import trim\n    trim()\n"
            "def unbound():\n    trim()\n    clean()\n"
        ),
        "star.py": "from app.tools.text import *\ndef starred():\n    trim()\n",
    }

    clean, trim = "app/tools/text.py:clean", "app/tools/text.py:trim"
    assert _targets(sources, "one") == {clean}
    assert _targets(sources, "two") == {trim}
    for caller in ("dotted", "aliased", "renamed", "module"):
        assert _targets(sources, caller) == {clean}
    assert _targets(sources, "local") == {trim}
    assert _targets(sources, "starred") == {trim}
    assert _targets(sources, "unbound") == set()
    assert {evidence for *_, evidence in _links(sources)} == {"import"}


def test_python_reexports_are_followed_and_cycles_end() -> None:
    sources = {
        "pkg/__init__.py": "from .api import run\nfrom .loop import lost\nfrom . import api\n",
        "pkg/api/__init__.py": "from .impl import start as run\n",
        "pkg/api/impl.py": "def start():\n    pass\n",
        "pkg/loop.py": "from pkg import lost\n",
        "main.py": (
            "import pkg\nfrom pkg import run, lost\n"
            "def direct():\n    run()\n"
            "def through():\n    pkg.api.run()\n"
            "def cyclic():\n    lost()\n"
        ),
    }

    assert _targets(sources, "direct") == {"pkg/api/impl.py:start"}
    assert _targets(sources, "through") == {"pkg/api/impl.py:start"}
    assert _targets(sources, "cyclic") == set()


@pytest.mark.parametrize(
    "body",
    [
        "def caller(clean):\n    clean()\n",
        "def caller():\n    clean = make()\n    clean()\n",
        "def caller(items):\n    for clean in items:\n        clean()\n",
        "def caller():\n    with make() as clean:\n        clean()\n",
        "def caller(value):\n    match value:\n        case [clean]:\n            clean()\n",
        "def caller(*clean):\n    clean()\n",
    ],
)
def test_python_locals_shadow_functions_and_imports(body: str) -> None:
    defined = {"a.py": f"def clean():\n    pass\n{body}"}
    imported = {"b.py": "def clean():\n    pass\n", "a.py": f"from b import clean\n{body}"}

    assert _links(defined) == set()
    assert _links(imported) == set()


def test_python_methods_are_not_visible_as_bare_names() -> None:
    sources = {
        "a.py": (
            "class Service:\n"
            "    def check(self):\n        pass\n"
            "    def bare(self):\n        check()\n"
            "    def own(self):\n        self.check()\n"
            "    @classmethod\n    def build(cls):\n        cls.check()\n"
            "    @staticmethod\n    def loose(self):\n        self.check()\n"
            "    def nested(self):\n"
            "        def inner():\n            self.check()\n"
            "        inner()\n"
        )
    }

    assert _links(sources) == {
        ("Service.own", "a.py:Service.check", "lexical_scope"),
        ("Service.build", "a.py:Service.check", "lexical_scope"),
        ("Service.nested.inner", "a.py:Service.check", "lexical_scope"),
        ("Service.nested", "a.py:Service.nested.inner", "lexical_scope"),
    }


def test_python_inheritance_crosses_files() -> None:
    sources = {
        "base.py": "class Base:\n    def close(self):\n        pass\n    def run(self):\n        pass\n",
        "child.py": (
            "import base\nfrom vendor import Unknown\n"
            "class Child(base.Base):\n"
            "    def run(self):\n        super().run()\n        self.close()\n"
            "class Mixed(Unknown, base.Base):\n"
            "    def stop(self):\n        self.close()\n"
        ),
    }

    assert _links(sources) == {
        ("Child.run", "base.py:Base.run", "receiver_type"),
        ("Child.run", "base.py:Base.close", "receiver_type"),
    }


def test_python_shared_base_comes_after_its_subclasses() -> None:
    sources = {
        "a.py": (
            "class Top:\n    def go(self):\n        pass\n"
            "class Left(Top):\n    pass\n"
            "class Right(Top):\n    def go(self):\n        pass\n"
            "class Both(Left, Right):\n    def call(self):\n        self.go()\n"
        )
    }

    assert _targets(sources, "Both.call") == {"a.py:Right.go"}


@pytest.mark.parametrize(
    "body",
    [
        "def use(client: Client):\n    client.send()\n",
        'def use(client: "Client | None" = None):\n    client.send()\n',
        "def use(clients: list[Client]):\n    for client in clients:\n        client.send()\n",
        "def use():\n    Client().send()\n",
        "def use():\n    Client.send(None)\n",
        "def use():\n    client = Client()\n    client.send()\n",
        "def use():\n    client: Client = unknown()\n    client.send()\n",
        "async def use():\n    client = await connect()\n    client.send()\n",
        "def use():\n    client = asyncio.run(connect())\n    client.send()\n",
        "def use():\n    with session() as client:\n        client.send()\n",
        "async def use():\n    async with stream() as client:\n        client.send()\n",
        "def use():\n    with Client() as client:\n        client.send()\n",
        "def use():\n    make().send()\n",
        "def use(holder: Holder):\n    holder.client.send()\n    holder.lazy.send()\n",
        "def use():\n    send = Client().send\n    send()\n",
        "client = Client()\ndef use():\n    client.send()\n",
    ],
)
def test_python_receiver_types(body: str) -> None:
    sources = {
        "client.py": (
            "from contextlib import contextmanager, asynccontextmanager\n"
            "from typing import AsyncIterator, Awaitable, Iterator\n"
            "class Client:\n"
            "    def __enter__(self):\n        return self\n"
            "    def send(self):\n        pass\n"
            "def connect() -> Awaitable[Client]:\n    pass\n"
            "def make():\n    client = Client()\n    return client\n"
            "@contextmanager\ndef session() -> Iterator[Client]:\n    yield Client()\n"
            "@asynccontextmanager\nasync def stream() -> AsyncIterator[Client]:\n    yield Client()\n"
            "class Holder:\n"
            "    def __init__(self, client: Client):\n        self.client = client\n"
            "    @property\n    def lazy(self) -> Client:\n        return self.client\n"
        ),
        "app.py": f"import asyncio\nfrom client import *\n{body}",
    }

    assert "client.py:Client.send" in _targets(sources, "use")


@pytest.mark.parametrize(
    "body",
    [
        "def use(client):\n    client.send()\n",
        "def use(client: Client | Other):\n    client.send()\n",
        "def use(flag):\n    client = Client()\n    if flag:\n        client = Other()\n    client.send()\n",
        "def use():\n    client = connect()\n    client.send()\n",
        "def use():\n    stream = session()\n    stream.send()\n",
        "def use():\n    clients = [Client()]\n    clients.send()\n",
    ],
)
def test_python_uncertain_receivers_are_not_linked(body: str) -> None:
    sources = {
        "app.py": (
            "from contextlib import contextmanager\n"
            "class Client:\n    def send(self):\n        pass\n"
            "class Other:\n    def send(self):\n        pass\n"
            "def connect():\n    return registry['client']\n"
            "@contextmanager\ndef session() -> 'Iterator[Client]':\n    yield Client()\n"
            f"{body}"
        )
    }

    assert not any(target.endswith(".send") for target in _targets(sources, "use"))


def test_python_overload_stubs_do_not_hide_the_implementation() -> None:
    sources = {
        "a.py": (
            "@overload\ndef load(x: int): ...\n"
            "@overload\ndef load(x: str): ...\n"
            "def load(x):\n    pass\n"
            "def use():\n    load(1)\n"
        )
    }

    functions, (internal, _, ambiguous) = _resolve(sources)
    implementation = [item for item in functions if item["name"] == "load"][-1]
    assert [call["target_id"] for call in internal] == [implementation["entity_id"]]
    assert ambiguous == {}


def test_python_third_party_and_stdlib_names_are_not_captured() -> None:
    body = "import {0}\nfrom {0} import get\ndef use():\n    {0}.get()\n    get()\n"
    helper = "def get():\n    pass\n"

    # Another directory's file, a package's sibling, the standard library, and a
    # wrapper that itself imports the installed package.
    assert _links({"tests/redis.py": helper, "app/a.py": body.format("redis")}) == set()
    assert (
        _links({"app/__init__.py": "", "app/redis.py": helper, "app/a.py": body.format("redis")})
        == set()
    )
    assert _links({"logging.py": helper, "a.py": body.format("logging")}) == set()
    assert _links({"redis.py": f"import redis\n{helper}", "a.py": body.format("redis")}) == set()
    # A script directory and a src root do provide top-level modules.
    assert _links({"redis.py": helper, "a.py": body.format("redis")})
    assert _links({"src/lib/__init__.py": helper, "tests/a.py": body.format("lib")})


def test_python_module_found_under_two_roots_is_ambiguous() -> None:
    sources = {
        "util.py": "def go():\n    pass\n",
        "src/util.py": "def go():\n    pass\n",
        "a.py": "from util import go\ndef use():\n    go()\n",
    }

    assert _links(sources) == set()


# JavaScript and TypeScript


def test_javascript_imports_in_every_spelling() -> None:
    sources = {
        "src/api.ts": (
            "export function load() {}\n"
            "const hidden = () => {};\n"
            "export { hidden as shown };\n"
            "export default function main() {}\n"
        ),
        "src/lib/index.js": "export * from '../api';\nexport { load as fetchAll } from '../api.js';\nexport * as api from '../api';\n",
        "src/old.js": "function run() {}\nfunction inner() {}\nmodule.exports = { run, go: inner };\n",
        "src/one.js": "module.exports = single;\nfunction single() {}\n",
        "src/app.jsx": (
            "import main, { load as get, shown } from './api';\n"
            "import * as api from './api.js';\n"
            "import { load, fetchAll, api as nested } from './lib';\n"
            "import { load as aliased } from '@/api';\n"
            "import { load as pkg } from 'api';\n"
            "const { run, go: went } = require('./old');\n"
            "const old = require('./old');\n"
            "const single = require('./one');\n"
            "function named() { get(); shown(); }\n"
            "function byDefault() { main(); }\n"
            "function namespace() { api.load(); }\n"
            "function barrel() { load(); fetchAll(); nested.load(); }\n"
            "function alias() { aliased(); }\n"
            "function external() { pkg(); hidden(); }\n"
            "function common() { run(); went(); old.go(); single(); }\n"
        ),
    }

    load = "src/api.ts:load"
    assert _targets(sources, "named") == {load, "src/api.ts:hidden"}
    assert _targets(sources, "byDefault") == {"src/api.ts:main"}
    assert _targets(sources, "namespace") == {load}
    assert _targets(sources, "barrel") == {load}
    assert _targets(sources, "alias") == {load}
    assert _targets(sources, "external") == set()
    assert _targets(sources, "common") == {
        "src/old.js:run", "src/old.js:inner", "src/one.js:single",
    }


def test_javascript_reexport_cycles_end() -> None:
    sources = {
        "a.js": "export * from './b';\n",
        "b.js": "export * from './a';\nexport function real() {}\n",
        "c.js": "import { real, lost } from './a';\nfunction use() { real(); lost(); }\n",
    }

    assert _targets(sources, "use") == {"b.js:real"}


def test_javascript_scopes_and_shadowing() -> None:
    sources = {
        "a.js": (
            "function send() {}\n"
            "class Client {\n"
            "  send() {}\n"
            "  bare() { send(); }\n"
            "  own() { this.send(); }\n"
            "  static make() { this.send(); }\n"
            "  lost() { function f() { this.send(); } f(); }\n"
            "}\n"
            "function parameter(send) { send(); }\n"
            "function destructured({ a: send }) { send(); }\n"
            "function local() { const send = pick(); send(); }\n"
            "function literal() { 'x'.send(); }\n"
            "const helpers = { send() {}, all() { this.send(); }, plain: send };\n"
            "function object() { helpers.send(); }\n"
            "function property() { helpers.plain(); }\n"
        )
    }

    assert _targets(sources, "Client.bare") == {"a.js:send"}
    assert _targets(sources, "Client.own") == {"a.js:Client.send"}
    assert _targets(sources, "Client.make") == {"a.js:Client.send"}
    assert _targets(sources, "Client.lost") == {"a.js:Client.lost.f"}
    assert _targets(sources, "Client.lost.f") == set()
    for caller in ("parameter", "destructured", "local", "literal"):
        assert _targets(sources, caller) == set()
    assert _targets(sources, "helpers.all") == {"a.js:helpers.send"}
    assert _targets(sources, "object") == {"a.js:helpers.send"}
    assert _targets(sources, "property") == {"a.js:send"}


def test_functions_in_separate_callbacks_do_not_see_each_other() -> None:
    sources = {
        "a.test.js": (
            "describe('one', () => { function setup() {} });\n"
            "describe('two', () => { function setup(x) {} function use() { setup(); } });\n"
            "function outside() { setup(); }\n"
        )
    }

    functions, (internal, _, ambiguous) = _resolve(sources)
    second = next(item for item in functions if item["signature"] == "(x)")
    assert [call["target_id"] for call in internal] == [second["entity_id"]]
    assert ambiguous == {}


def test_typescript_receiver_types_and_inheritance() -> None:
    sources = {
        "base.ts": "export abstract class Base { close(): void {} }\n",
        "client.ts": (
            "import { Base } from './base';\n"
            "export class Client extends Base {\n"
            "  send(): Client { super.close(); return this; }\n"
            "}\n"
            "export async function connect(): Promise<Client> { return new Client(); }\n"
            "export const make = () => new Client();\n"
            "export namespace tools { export function fix(): void {} }\n"
        ),
        "app.tsx": (
            "import * as lib from './client';\n"
            "import { Client, connect, make, tools } from './client';\n"
            "class App {\n"
            "  private field = new Client();\n"
            "  constructor(private injected: Client) {}\n"
            "  fields() { this.field.send(); this.injected.close(); }\n"
            "}\n"
            "function typed(client: Client | null) { client?.send(); }\n"
            "function each(clients: Client[]) { for (const c of clients) { c.send(); } }\n"
            "function created() { new lib.Client().send().close(); }\n"
            "async function awaited() { const c = await connect(); c.send(); }\n"
            "function inferred() { make().send(); }\n"
            "function cast(x: unknown) { (x as Client).send(); }\n"
            "function named() { tools.fix(); }\n"
            "function unknown(x: any, y: Client | App) { x.send(); y.send(); }\n"
        ),
    }

    send, close = "client.ts:Client.send", "base.ts:Base.close"
    assert _targets(sources, "Client.send") == {close}
    assert _targets(sources, "App.fields") == {send, close}
    for caller in ("typed", "each", "cast"):
        assert _targets(sources, caller) == {send}
    assert _targets(sources, "created") == {send, close}
    assert _targets(sources, "awaited") == {"client.ts:connect", send}
    assert _targets(sources, "inferred") == {"client.ts:make", send}
    assert _targets(sources, "named") == {"client.ts:tools.fix"}
    assert _targets(sources, "unknown") == set()


def test_same_name_is_never_linked_across_languages() -> None:
    sources = {
        "a.py": "from b import helper\ndef use():\n    helper()\n",
        "b.js": "export function helper() {}\n",
        "c.ts": "import { helper } from './b';\nfunction useIt() { helper(); }\n",
    }

    assert _links(sources) == {("useIt", "b.js:helper", "import")}


# Go


def test_go_packages_imports_and_receivers() -> None:
    sources = {
        "store/store.go": (
            "package store\n"
            "type Base struct{}\n"
            "func (b *Base) Close() {}\n"
            "type Store struct { *Base; next *Store }\n"
            "func New() (*Store, error) { helper(); return nil, nil }\n"
            "func hidden() {}\n"
        ),
        "store/methods.go": (
            "package store\n"
            "func helper() {}\n"
            "func (s *Store) Get() *Store { s.next.Get(); return s }\n"
        ),
        "other/other.go": "package other\nfunc helper() {}\nfunc Get() {}\n",
        "main.go": (
            "package main\n"
            'import (\n  "fmt"\n  st "github.com/owner/repository/store"\n  "example.com/mod/other"\n)\n'
            "func main() { s, err := st.New(); s.Get().Close(); _ = err }\n"
            "func field(all []*st.Store) { for _, s := range all { s.Get() } }\n"
            "func imported() { other.Get(); st.hidden(); fmt.Get() }\n"
            "func shadowed(other thing) { other.Get() }\n"
            "func literal() { s := &st.Store{}; s.Close() }\n"
            "func unknown(s fmt.Stringer) { s.Get(); helper() }\n"
        ),
    }

    get, close = "store/methods.go:Store.Get", "store/store.go:Base.Close"
    assert _targets(sources, "New") == {"store/methods.go:helper"}
    assert _targets(sources, "Store.Get") == {get}
    assert _targets(sources, "main") == {"store/store.go:New", get, close}
    assert _targets(sources, "field") == {get}
    assert _targets(sources, "imported") == {"other/other.go:Get"}
    assert _targets(sources, "literal") == {close}
    assert _targets(sources, "shadowed") == set()
    assert _targets(sources, "unknown") == set()
    assert ("New", "store/methods.go:helper", "package") in _links(sources)


@pytest.mark.parametrize(
    ("directory", "import_path", "linked"),
    [
        ("internal/util", "example.com/app/internal/util", True),
        ("backend/internal/util", "example.com/app/internal/util", True),
        ("errors", "github.com/pkg/errors", False),
        ("json", "encoding/json", False),
        ("internal/zap", "go.uber.org/zap", False),
    ],
)
def test_go_import_paths_match_directories(
    directory: str, import_path: str, linked: bool
) -> None:
    package = directory.rpartition("/")[2]
    sources = {
        f"{directory}/a.go": f"package {package}\nfunc Do() {{}}\n",
        "main.go": f'package main\nimport "{import_path}"\nfunc main() {{ {package}.Do() }}\n',
    }

    assert bool(_links(sources)) is linked
    if linked:
        sources[f"other/{directory}/a.go"] = f"package {package}\nfunc Do() {{}}\n"
        assert _links(sources) == set()


# Java


def test_java_members_imports_and_receivers() -> None:
    sources = {
        "src/com/a/Base.java": (
            "package com.a;\n"
            "public class Base { protected void close() {} static Base make() { return null; } }\n"
        ),
        "src/com/a/Util.java": "package com.a;\nclass Util { static void help() {} static void star() {} }\n",
        "src/com/b/Client.java": (
            "package com.b;\n"
            "import com.a.Base;\n"
            "import com.a.Util;\n"
            "import static com.a.Util.help;\n"
            "class Client extends Base {\n"
            "  private Client next;\n"
            "  void send() { close(); this.send(); super.close(); }\n"
            "  void statics() { help(); Util.star(); star(); }\n"
            "  void fields(java.util.List<Client> all) { next.send(); for (Client c : all) c.send(); }\n"
            "  void typed(Object o) { Base b = Base.make(); b.close(); o.send(); }\n"
            "  void variable(Runnable send) { send(); }\n"
            "  class Inner { void run() { send(); Client.this.send(); } }\n"
            "  void anonymous() { new Thread() { public void run() { new Client().send(); } }; }\n"
            "}\n"
        ),
        "src/com/b/Peer.java": "package com.b;\nclass Peer { void go(Client c) { c.close(); } void lost() { send(); } }\n",
        "src/com/c/Far.java": "package com.c;\nclass Far { void go(Client c) { c.send(); } }\n",
        "src/com/d/Stars.java": (
            "package com.d;\nimport com.b.*;\nimport static com.a.Util.*;\n"
            "class Stars { void go2(Client c) { c.send(); star(); } }\n"
        ),
    }

    close, send = "src/com/a/Base.java:Base.close", "src/com/b/Client.java:Client.send"
    make, util = "src/com/a/Base.java:Base.make", "src/com/a/Util.java:Util"
    assert _targets(sources, "Client.send") == {close, send}
    assert _targets(sources, "Client.statics") == {f"{util}.help", f"{util}.star"}
    assert _targets(sources, "Client.fields") == {send}
    assert _targets(sources, "Client.typed") == {make, close}
    assert _targets(sources, "Client.variable") == {send}
    assert _targets(sources, "Client.Inner.run") == {send}
    assert _targets(sources, "Client.anonymous.run") == {send}
    assert _targets(sources, "Peer.go") == {close}
    assert _targets(sources, "Peer.lost") == set()
    assert _targets(sources, "Far.go") == set()
    assert _targets(sources, "Stars.go2") == {send, f"{util}.star"}


def test_java_overloads_stay_ambiguous() -> None:
    _, (internal, external, ambiguous) = _resolve(
        {"A.java": "class A { void f(int a) {} void f(String a) {} void g() { f(1); } }\n"}
    )

    assert internal == external == []
    assert list(ambiguous.values()) == [["f"]]


# Stored symbols


def test_stored_symbols_hold_only_what_other_files_can_reach() -> None:
    (file,) = _identify(
        {"a.py": "class A:\n    def f(self, x):\n        secret = x\ndef g():\n    local = 1\n"}
    )

    encoded = encode_symbols(file.symbols)

    assert "secret" not in encoded and "local" not in encoded
    decoded = decode_symbols(encoded)
    assert decoded is not None
    assert encode_symbols(decoded) == encoded
    assert decode_symbols(None) is None
    assert decode_symbols('[0,"python"]') is None


def test_symbols_do_not_change_function_identity() -> None:
    (one,) = _identify({"a.py": "def f():\n    pass\n"})
    (two,) = _identify({"a.py": "from b import x\ndef f():\n    pass\n"})

    assert one.functions[0].entity_id == two.functions[0].entity_id
    assert one.symbols != two.symbols


def test_python_super_starts_after_the_named_class() -> None:
    sources = {
        "a.py": (
            "class Top:\n    def m(self): pass\n"
            "class Base(Top):\n    def m(self): pass\n"
            "class C(Base):\n"
            "    def m(self): pass\n"
            "    def skip(self): super(Base, self).m()\n"
            "    def own(self): super(C, self).m()\n"
            "    def unknown(self): super(missing(), self).m()\n"
            "    def unrelated(self): super(Other, self).m()\n"
            "    def copied(self, copy): super(C, copy).m()\n"
            "class Other(Top):\n    def m(self): pass\n"
        ),
    }

    assert _targets(sources, "C.skip") == {"a.py:Top.m"}
    assert _targets(sources, "C.own") == {"a.py:Base.m"}
    assert _targets(sources, "C.unknown") == set()
    assert _targets(sources, "C.unrelated") == set()
    assert _targets(sources, "C.copied") == {"a.py:Base.m"}


def test_functions_returning_each_other_take_bounded_work() -> None:
    count = 60
    ring = "".join(
        f"def f{index}(t):\n"
        + "".join(f"    if t == {step}: return f{(index + step) % count}(t)\n" for step in (1, 2, 3))
        for index in range(count)
    )
    stars = {
        f"p/m{index}.js": "".join(
            f"export * from './m{other}';\n" for other in range(30) if other != index
        )
        for index in range(30)
    }
    stars["p/m29.js"] += "export function deep() {}\n"
    sources = {
        "ring.py": ring + "def go():\n    f0(1).x()\n",
        **stars,
        "p/app.js": "import { deep, gone } from './m0';\nfunction use() { deep(); gone(); }\n",
    }

    started = time.perf_counter()
    links = _links(sources)

    assert time.perf_counter() - started < 5
    assert {target for caller, target, _ in links if caller == "go"} == {"ring.py:f0"}
    assert {target for caller, target, _ in links if caller == "use"} == {"p/m29.js:deep"}


@pytest.mark.parametrize("length", [5, 200])
def test_long_or_cyclic_chains_do_not_depend_on_the_order_of_calls(length: int) -> None:
    head = "class A:\n    def run(self): pass\ndef f0(): return A()\n"
    chain = [f"def f{index}(): return f{index - 1}()\n" for index in range(1, length)]
    uses = [f"def use{index}(): f{index}().run()\n" for index in range(length)]
    cycle = "def a(x): return b(x)\ndef b(x): return a(x)\ndef c(x): return a(x)\ndef d(): c(1).run()\n"
    source = head + "".join(chain)

    forwards = _links({"a.py": source + "".join(uses) + cycle})
    backwards = _links({"a.py": source + "".join(reversed(uses)) + cycle})

    assert forwards == backwards
    assert ("use4", "a.py:A.run", "receiver_type") in forwards


def test_go_promotes_the_shallowest_member() -> None:
    sources = {
        "a.go": (
            "package a\n"
            "type X struct{}\nfunc (x X) Target() {}\nfunc (x X) Deep() {}\n"
            "type A struct{ X }\ntype B struct{}\nfunc (b B) Target() {}\n"
            "type C struct {\n\tA\n\tB\n}\n"
            "type D struct{}\nfunc (d D) Target() {}\n"
            "type E struct {\n\tB\n\tD\n}\n"
            "type F struct{ X }\ntype G struct {\n\tA\n\tF\n}\n"
            "func shallow(c C) { c.Target() }\n"
            "func deep(c C) { c.Deep() }\n"
            "func tied(e E) { e.Target() }\n"
            "func diamond(g G) { g.Deep() }\n"
        ),
    }

    assert _targets(sources, "shallow") == {"a.go:B.Target"}
    assert _targets(sources, "deep") == {"a.go:X.Deep"}
    assert _targets(sources, "tied") == set()
    assert _targets(sources, "diamond") == set()


def test_javascript_imports_reach_only_exports() -> None:
    sources = {
        "lib.js": "export function target() {}\nfunction hidden() {}\n",
        "barrel.js": 'function target() {}\nexport * from "./lib.js";\n',
        "all.ts": (
            "export const arrow = () => {};\nexport const { picked } = make();\n"
            "export class K { static run() {} }\nexport namespace N { export function inner() {} }\n"
            "export abstract class Q { static go() {} }\n"
            "export async function later() {}\nexport default function main() {}\n"
        ),
        "common.js": (
            "function one() {}\nfunction two() {}\nfunction secret() {}\n"
            "exports.one = one;\nmodule.exports.two = two;\n"
        ),
        "use.js": (
            'import { target } from "./barrel.js";\nimport { hidden } from "./lib.js";\n'
            'import start, { arrow, K, N, Q, later } from "./all";\n'
            'const { one, secret } = require("./common");\nconst common = require("./common");\n'
            'const two = require("./common").two;\n'
            "function through() { target(); }\nfunction no() { hidden(); secret(); common.secret(); }\n"
            "function every() { arrow(); K.run(); N.inner(); Q.go(); later(); start(); }\n"
            "function old() { one(); common.one(); two(); }\n"
        ),
    }

    assert _targets(sources, "through") == {"lib.js:target"}
    assert _targets(sources, "no") == set()
    assert _targets(sources, "every") == {
        "all.ts:arrow", "all.ts:K.run", "all.ts:N.inner", "all.ts:Q.go", "all.ts:later", "all.ts:main",
    }
    assert _targets(sources, "old") == {"common.js:one", "common.js:two"}


def test_go_import_binds_the_package_clause_name() -> None:
    sources = {
        "util/a.go": "package helper\nfunc Target() {}\n",
        "util/a_test.go": "package helper_test\nfunc Other() {}\n",
        "main.go": (
            'package main\nimport "github.com/owner/repository/util"\n'
            "func use() { helper.Target() }\nfunc wrong() { util.Target() }\n"
        ),
    }

    assert _targets(sources, "use") == {"util/a.go:Target"}
    assert _targets(sources, "wrong") == set()


@pytest.mark.parametrize(
    "stored", ["{", "[]", "{}", "3", "null", '[2,"python","",[],[]]', '[2,"python","",[["m"]],[]]']
)
def test_malformed_symbols_count_as_missing(stored: str) -> None:
    assert decode_symbols(stored) is None


def test_python_names_that_only_look_like_a_class() -> None:
    sources = {
        "a.py": (
            "class Item:\n    def run(self): pass\n"
            "class Config:\n    def load(self): pass\n"
            "class Field:\n    def __get__(self, owner, kind): return 1\n    def get(self): pass\n"
            "class Tools:\n"
            "    def run(self): pass\n"
            "    @staticmethod\n    def same(x: Item) -> Item: return x\n"
            "class App:\n"
            "    class Config:\n        pass\n"
            "    config = Config()\n    typed: Config\n    data = Field()\n"
            "    def make(self) -> Config: return self.config\n"
            "    def shadowed(self, given: Config):\n"
            "        self.config.load()\n        self.typed.load()\n        self.make().load()\n        given.load()\n"
            "    def described(self): self.data.get()\n"
            "    def body(self): Config().load()\n"
            "class Box[Item]:\n    def get(self) -> Item: ...\n"
            "def first[Item](x: Item) -> Item: return x\n"
            "def static(): Tools.same(1).run()\n"
            "def generic(box: Box):\n    box.get().run()\n    first(1).run()\n"
            "def slices(xs: list[Item]):\n    xs[1:].run()\n"
            "def sliced(xs: list[Item]):\n    for x in xs[1:]:\n        x.run()\n    xs[1:][0].run()\n"
        ),
    }

    assert _targets(sources, "App.shadowed") == {"a.py:App.make"}
    assert _targets(sources, "App.described") == set()
    assert _targets(sources, "App.body") == {"a.py:Config.load"}
    assert _targets(sources, "static") == {"a.py:Tools.same", "a.py:Item.run"}
    assert _targets(sources, "generic") == {"a.py:Box.get", "a.py:first"}
    assert _targets(sources, "slices") == set()
    assert _targets(sources, "sliced") == {"a.py:Item.run"}


def test_type_parameters_are_not_classes_in_other_languages() -> None:
    sources = {
        "a.ts": (
            "class Item { run() {} }\nclass Box<Item> { value: Item; get(): Item { return this.value; } }\n"
            "function first<Item>(x: Item): Item { return x; }\n"
            "function ts(b: Box<number>) { b.get().run(); b.value.run(); first(1).run(); }\n"
        ),
        "A.java": (
            "class Item { void run() {} }\n"
            "class Box<Item> { Item value; Item get() { return value; } }\n"
            "class Use { <Item> Item first(Item x) { return x; }\n"
            "  void java(Box b) { b.get().run(); b.value.run(); first(1).run(); } }\n"
        ),
        "a.go": (
            "package a\ntype Item struct{}\nfunc (i Item) Run() {}\n"
            "func First[Item any](x Item) Item { return x }\nfunc golang() { First(1).Run() }\n"
        ),
    }

    assert _targets(sources, "ts") == {"a.ts:Box.get", "a.ts:first"}
    assert _targets(sources, "Use.java") == {"A.java:Box.get", "A.java:Use.first"}
    assert _targets(sources, "golang") == {"a.go:First"}


def test_python_star_import_honours_all() -> None:
    sources = {
        "a.py": '__all__ = ["shown", "_odd"]\ndef shown(): pass\ndef _odd(): pass\ndef hidden(): pass\n',
        "b.py": '__all__ = names()\ndef dynamic(): pass\n',
        "use.py": "from a import *\nfrom b import *\ndef go():\n    shown()\n    _odd()\n    hidden()\n    dynamic()\n",
        "direct.py": "from a import hidden\ndef named():\n    hidden()\n",
    }

    assert _targets(sources, "go") == {"a.py:shown", "a.py:_odd", "b.py:dynamic"}
    assert _targets(sources, "named") == {"a.py:hidden"}


def test_python_star_import_follows_the_last_all() -> None:
    sources = {
        "empty.py": "__all__ = []\ndef unlisted(): pass\n",
        "again.py": (
            '__all__ = ["old"]\n__all__ = [\n    # public\n    "new",\n]\n__all__ += ["more"]\n'
            "def old(): pass\ndef new(): pass\ndef more(): pass\n"
        ),
        "either.py": (
            'if FAST:\n    __all__ = ["one"]\nelse:\n    __all__ = ["two"]\n'
            "def one(): pass\ndef two(): pass\n"
        ),
        "use.py": (
            "from empty import *\nfrom again import *\nfrom either import *\n"
            "def go():\n    unlisted()\n    old()\n    new()\n    more()\n    one()\n    two()\n"
        ),
    }

    assert _targets(sources, "go") == {"again.py:new", "again.py:more", "either.py:one", "either.py:two"}


def test_python_defaults_and_optional_imports_keep_their_type() -> None:
    sources = {
        "client.py": "class Client:\n    def send(self): pass\ndef fast(): pass\n",
        "a.py": (
            "from client import Client\n"
            "try:\n    from client import fast\nexcept ImportError:\n    fast = None\n"
            "def target(): pass\n"
            "class S:\n"
            "    def __init__(self, c: Client | None = None, other=None):\n"
            "        self.one = c or Client()\n"
            "        self.two = c if c else Client()\n"
            "        self.three = other or Client()\n"
            "    def first(self): self.one.send()\n"
            "    def second(self): self.two.send()\n"
            "    def third(self): self.three.send()\n"
            "def optional(): fast()\n"
            "def comprehension(xs):\n    ys = [target for target in xs]\n    target()\n"
            "def inside(xs): return [target() for target in xs]\n"
            "def kept(xs: list[Client]):\n    any(x.send() for x in xs)\n    x.send()\n"
            "def walrus(xs):\n    [y for x in xs if (y := Client())]\n    y.send()\n"
        ),
    }

    send = "client.py:Client.send"
    assert _targets(sources, "S.first") == {send}
    assert _targets(sources, "S.second") == {send}
    assert _targets(sources, "S.third") == set()
    assert _targets(sources, "optional") == {"client.py:fast"}
    assert _targets(sources, "comprehension") == {"a.py:target"}
    assert _targets(sources, "inside") == set()
    assert _targets(sources, "kept") == {send}
    assert _targets(sources, "walrus") == {send}


def test_python_regular_package_beats_a_plain_directory() -> None:
    sources = {
        "foo/__init__.py": "",
        "foo/a.py": "def f(): pass\ndef g(): pass\n",
        "tests/foo/test_a.py": "from foo.a import f\nfrom foo import a\ndef use():\n    f()\n    a.g()\n",
    }

    assert _targets(sources, "use") == {"foo/a.py:f", "foo/a.py:g"}


def test_javascript_blocks_scope_const_and_let() -> None:
    sources = {
        "a.ts": (
            "export class A { run() {} }\nexport class B { run() {} }\n"
            "function first(x) { if (x) { const s = new A(); s.run(); } else { const s = new B(); } }\n"
            "function outer(x) { const s = new A(); { const s = x; s.run(); } }\n"
            "function later(x) { let s; if (x) { const made = new A(); s = made; } s.run(); }\n"
            "function hoisted(x) { if (x) { var s = new A(); function inner() {} } s.run(); inner(); }\n"
            "function build(x) { if (x) { const made = new A(); return made; } return null; }\n"
            "function built() { build(1).run(); }\n"
            "function loop(xs: A[]) { for (const s of xs) { s.run(); } s.run(); }\n"
            "function either(c: A | null) { const s = c || new A(); s.run(); const t = c ?? new B(); t.run(); }\n"
            "function chosen(c?: A) { const s = c ? c : new A(); s.run(); }\n"
        ),
        "c.js": "function f() {}\nif (x) { module.exports = { f }; }\n",
        "d.js": 'const c = require("./c");\nfunction conditional() { c.f(); }\n',
    }

    run = "a.ts:A.run"
    assert _targets(sources, "first") == {run}
    assert _targets(sources, "outer") == set()
    assert _targets(sources, "later") == {run}
    assert _targets(sources, "hoisted") == {run, "a.ts:hoisted.inner"}
    assert _targets(sources, "built") == {run, "a.ts:build"}
    assert _targets(sources, "loop") == {run}
    assert _targets(sources, "either") == {run}
    assert _targets(sources, "chosen") == {run}
    assert _targets(sources, "conditional") == {"c.js:f"}
