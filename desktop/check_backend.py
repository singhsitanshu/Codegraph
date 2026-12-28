"""Check the frozen backend without a database, internet access or real data.

prepare-backend.sh freezes this next to the backend and runs it in a sandbox.
"""

import asyncio
import importlib
import os
import pkgutil
import socket
import sys
import tempfile
from pathlib import Path


# desktop_main.py sets these too. Nothing may reach a real service or real data.
os.environ["SETTINGS_ENV_FILE"] = ""
os.environ["TIKTOKEN_CACHE_DIR"] = str(Path(sys.executable).resolve().parents[1] / "tiktoken")
os.environ["NEO4J_URI"] = "bolt://127.0.0.1:1"
os.environ["NEO4J_PASSWORD"] = "dummy"
os.environ["EMBEDDING_CACHE_PATH"] = str(Path(tempfile.mkdtemp()) / "embeddings.sqlite3")

import app
import httpx
import tree_sitter_go
import tree_sitter_java
import tree_sitter_javascript
import tree_sitter_python
import tree_sitter_typescript
import uvicorn
from tree_sitter import Language, Parser


def check_imports() -> None:
    names = [module.name for module in pkgutil.walk_packages(app.__path__, "app.")]
    assert "app.main" in names, names
    for name in names:
        importlib.import_module(name)
    for name in (
        "desktop_llama",
        "desktop_neo4j",
        "desktop_runtime",
        "httptools",
        "langchain_anthropic",
        "langgraph.prebuilt",
        "neo4j._codec.packstream._rust",
        "sqlite3",
        "ssl",
        "uvloop",
        "websockets",
    ):
        importlib.import_module(name)
    print(f"imported {len(names)} app modules")


def check_tokens() -> None:
    from app.tokens import count_tokens

    assert count_tokens("def hello(): pass") > 0
    assert count_tokens("def hello(): pass", "unknown-model") > 0


def check_parsers() -> None:
    for grammar, code in (
        (tree_sitter_go.language(), "package main\nfunc f() {}"),
        (tree_sitter_java.language(), "class A { void f() {} }"),
        (tree_sitter_javascript.language(), "function f() {}"),
        (tree_sitter_python.language(), "def f(): pass"),
        (tree_sitter_typescript.language_typescript(), "function f(): void {}"),
        (tree_sitter_typescript.language_tsx(), "const f = () => <a/>"),
    ):
        assert not Parser(Language(grammar)).parse(code.encode()).root_node.has_error


async def check_server() -> None:
    from app.main import app as application

    with socket.create_server(("127.0.0.1", 0)) as listener:
        port = listener.getsockname()[1]
        # Startup would connect to Neo4j, so only the HTTP server is started.
        server = uvicorn.Server(uvicorn.Config(application, lifespan="off", log_level="warning"))
        serving = asyncio.create_task(server.serve([listener]))
        while not server.started:
            assert not serving.done(), "the server stopped"
            await asyncio.sleep(0.05)
        async with httpx.AsyncClient(trust_env=False) as client:
            health = await client.get(f"http://127.0.0.1:{port}/health")
            schema = await client.get(f"http://127.0.0.1:{port}/openapi.json")
        server.should_exit = True
        await serving
    assert health.json() == {"status": "ok"}
    assert "/api/chat" in schema.json()["paths"]


assert getattr(sys, "frozen", False)
check_imports()
check_tokens()
check_parsers()
asyncio.run(asyncio.wait_for(check_server(), 30))
print("frozen backend check passed")
