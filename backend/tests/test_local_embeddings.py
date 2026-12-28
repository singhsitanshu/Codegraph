"""Local embeddings, run against a fake Ollama and a fake bundled llama.cpp server."""

import asyncio
import json
import math

import httpx
import pytest

from app.config import settings
from app.embeddings import local
from app.embeddings.local import (
    LOCAL_EMBEDDING_DIMENSIONS,
    MAX_INPUT_BYTES,
    OLLAMA_MODEL,
    LocalEmbedder,
    LocalEmbeddingError,
    document_text,
    get_local_embedder,
    llama_runtime,
    ollama_runtime,
)


DIGEST = "a" * 64


def _vector(value: float) -> list[float]:
    return [value, 1.0] + [0.0] * (LOCAL_EMBEDDING_DIMENSIONS - 2)


class FakeOllama:
    """Answers with vectors that identify their text, and records every request."""

    def __init__(self) -> None:
        self.models = [{"name": OLLAMA_MODEL, "digest": DIGEST}]
        self.requests: list[httpx.Request] = []
        self.client_options: list[dict] = []
        self.answer = None
        self.active = self.most_active = 0

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        self.active += 1
        self.most_active = max(self.most_active, self.active)
        try:
            await asyncio.sleep(0)
            if self.answer is not None:
                return self.answer(request)
            if request.url.path == "/api/tags":
                return httpx.Response(200, json={"models": self.models})
            inputs = json.loads(request.content)["input"]
            return httpx.Response(200, json={"embeddings": [_vector(len(t)) for t in inputs]})
        finally:
            self.active -= 1

    @property
    def bodies(self) -> list[dict]:
        return [json.loads(r.content) for r in self.requests if r.url.path == "/api/embed"]


@pytest.fixture(autouse=True)
def ollama(tmp_path, monkeypatch) -> FakeOllama:
    for name in ("DESKTOP", "LLAMA_URL", "LLAMA_TOKEN", "LLAMA_DIGEST"):
        monkeypatch.delenv(f"CODEGRAPH_{name}", raising=False)
    fake = FakeOllama()
    real_client = httpx.AsyncClient

    def client(**options):
        fake.client_options.append(options)
        return real_client(**options, transport=httpx.MockTransport(fake))

    monkeypatch.setattr(local.httpx, "AsyncClient", client)
    monkeypatch.setattr(settings, "EMBEDDING_CACHE_PATH", str(tmp_path / "embeddings.sqlite3"))
    return fake


def _run(method: str, texts: list[str], digest: str = DIGEST) -> list[list[float]]:
    async def run():
        return await getattr(LocalEmbedder(ollama_runtime(digest)), method)(texts)

    return asyncio.run(run())


def _ratios(vectors: list[list[float]]) -> list[int]:
    return [round(vector[0] / vector[1]) for vector in vectors]


def test_the_installed_model_is_found_without_a_download(ollama) -> None:
    embedder = asyncio.run(get_local_embedder())

    assert embedder is not None and DIGEST in embedder.version
    assert [(r.method, str(r.url)) for r in ollama.requests] == [
        ("GET", "http://127.0.0.1:11434/api/tags")
    ]


@pytest.mark.parametrize("models", [
    [],
    None,
    ["text"],
    [{"name": "qwen3-embedding:latest", "digest": DIGEST}],
    [{"name": "qwen3-embedding:0.6b-fp16", "digest": DIGEST}],
    [{"name": OLLAMA_MODEL}],
    [{"name": OLLAMA_MODEL, "digest": "short"}],
    [{"name": OLLAMA_MODEL, "digest": DIGEST, "remote_host": "https://ollama.com"}],
])
def test_any_other_model_is_unavailable(ollama, models) -> None:
    ollama.models = models

    assert asyncio.run(get_local_embedder()) is None
    assert len(ollama.requests) == 1


def _refuse(request):
    raise httpx.ConnectError("refused", request=request)


FAILURES = [
    _refuse,
    lambda request: httpx.Response(500),
    lambda request: httpx.Response(307, headers={"location": "https://example.com/"}),
    lambda request: httpx.Response(200, text="not json"),
    lambda request: httpx.Response(200, json=[]),
]


@pytest.mark.parametrize("answer", FAILURES)
def test_a_failing_ollama_is_unavailable(ollama, answer) -> None:
    ollama.answer = answer

    assert asyncio.run(get_local_embedder()) is None
    assert len(ollama.requests) == 1


@pytest.mark.parametrize("method", ["documents", "queries"])
@pytest.mark.parametrize("answer", FAILURES)
def test_a_failed_embedding_request_raises(ollama, answer, method) -> None:
    ollama.answer = answer

    with pytest.raises(LocalEmbeddingError):
        _run(method, ["text"])
    assert len(ollama.requests) == 1


def test_every_client_ignores_proxies_and_redirects(ollama) -> None:
    asyncio.run(get_local_embedder())
    _run("documents", ["text"])
    _run("queries", ["text"])

    assert len(ollama.client_options) == 3
    for options in ollama.client_options:
        assert options["trust_env"] is False and options["follow_redirects"] is False
        assert None not in options["timeout"].as_dict().values()
    assert {str(r.url) for r in ollama.requests} == {
        "http://127.0.0.1:11434/api/tags", "http://127.0.0.1:11434/api/embed",
    }


def test_only_queries_carry_the_instruction(ollama) -> None:
    _run("documents", ["def pay(): ..."])
    _run("queries", ["where are {payments} made?"])

    documents, queries = ollama.bodies
    assert documents == {
        "model": "qwen3-embedding:0.6b",
        "input": ["def pay(): ..."],
        "truncate": False,
        "dimensions": 1024,
        "options": {"num_ctx": 8192},
    }
    (query,) = queries["input"]
    assert query.startswith("Instruct: ")
    assert query.endswith("\nQuery:where are {payments} made?")


def test_vectors_are_normalized_and_keep_the_input_order(ollama) -> None:
    texts = ["x" * size for size in range(1, 71)]
    texts.append(texts[0])

    vectors = _run("documents", texts)

    assert _ratios(vectors) == [*range(1, 71), 1]
    assert all(math.isclose(math.hypot(*vector), 1) for vector in vectors)
    sent = [text for body in ollama.bodies for text in body["input"]]
    assert sorted(sent) == sorted(set(texts))
    assert max(len(body["input"]) for body in ollama.bodies) == local.MAX_REQUEST_TEXTS
    assert ollama.most_active == 2


@pytest.mark.parametrize("embeddings", [
    None,
    [],
    [_vector(1), _vector(1)],
    [[1.0]],
    ["text"],
    [[0.0] * LOCAL_EMBEDDING_DIMENSIONS],
    [[None] * LOCAL_EMBEDDING_DIMENSIONS],
    [[True] * LOCAL_EMBEDDING_DIMENSIONS],
    [_vector(math.nan)],
    [_vector(math.inf)],
    [_vector(10**400)],
])
def test_invalid_vectors_raise_and_are_not_cached(ollama, embeddings) -> None:
    ollama.answer = lambda request: httpx.Response(
        200, content=json.dumps({"embeddings": embeddings})
    )
    with pytest.raises(LocalEmbeddingError):
        _run("documents", ["text"])

    ollama.answer = None
    assert _ratios(_run("documents", ["text"])) == [4]
    assert len(ollama.bodies) == 2


def test_documents_are_cached_for_one_version_and_queries_never(ollama, monkeypatch) -> None:
    first = _run("documents", ["one"])
    assert _run("documents", ["one", "three"]) == [first[0], *_run("documents", ["three"])]
    assert [body["input"] for body in ollama.bodies] == [["one"], ["three"]]

    _run("documents", ["one"], digest="b" * 64)
    monkeypatch.setattr(local, "QUERY_TEMPLATE", "Instruct: other\nQuery:{query}")
    _run("documents", ["one"])
    assert len(ollama.bodies) == 4

    _run("queries", ["one"])
    _run("queries", ["one"])
    assert len(ollama.bodies) == 6


@pytest.mark.parametrize("name, value", [
    ("DOCUMENT_TEMPLATE", "{code}"), ("QUERY_TEMPLATE", "{query}"),
    ("LOCAL_EMBEDDING_DIMENSIONS", 512),
])
def test_the_version_follows_everything_that_shapes_a_vector(monkeypatch, name, value) -> None:
    version = LocalEmbedder(ollama_runtime(DIGEST)).version
    assert version == LocalEmbedder(ollama_runtime(DIGEST)).version
    assert version != LocalEmbedder(ollama_runtime("b" * 64)).version

    monkeypatch.setattr(local, name, value)
    assert LocalEmbedder(ollama_runtime(DIGEST)).version != version


def test_a_failed_batch_stops_the_remaining_ones(ollama) -> None:
    ollama.answer = lambda request: httpx.Response(500)

    with pytest.raises(LocalEmbeddingError, match="HTTP 500"):
        _run("documents", [f"text {index}" for index in range(320)])
    assert len(ollama.requests) < 20


@pytest.mark.parametrize("method", ["documents", "queries"])
def test_blank_and_empty_inputs_need_no_request(ollama, method) -> None:
    assert _run(method, []) == []
    with pytest.raises(LocalEmbeddingError, match="must not be blank"):
        _run(method, ["text", "  "])
    assert ollama.requests == []


def test_document_text_describes_the_function() -> None:
    function = {
        "qualified_name": "Cart.add", "signature": "(self, item)",
        "file_path": "shop/cart.py", "raw_code": "def add(self, item): {}",
    }

    assert document_text(function) == (
        "Function: Cart.add\nSignature: (self, item)\nFile: shop/cart.py\n\n"
        "def add(self, item): {}"
    )
    assert "Signature: \n" in document_text({**function, "signature": None})


def test_inputs_are_bounded_in_bytes(ollama) -> None:
    text = document_text({
        "qualified_name": "n" * 9000, "signature": "(" * 9000,
        "file_path": "é" * 9000, "raw_code": "BODY" + "€" * 9000,
    })
    assert "BODY€" in text and "�" not in text
    assert MAX_INPUT_BYTES - 3 < len(text.encode()) <= MAX_INPUT_BYTES < local.CONTEXT_TOKENS

    _run("documents", ["€" * 9000, "lone \ud800"])
    _run("queries", ["€" * 9000])
    sent = [text for body in ollama.bodies for text in body["input"]]
    assert len(sent) == 3
    assert all(len(text.encode()) <= MAX_INPUT_BYTES for text in sent)


LLAMA_URL = "http://127.0.0.1:52011"


@pytest.fixture
def desktop(ollama, monkeypatch) -> FakeOllama:
    """The desktop app's environment and a healthy bundled server."""

    def answer(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/health":
            return httpx.Response(200, json={"status": "ok"})
        items = [
            {"object": "embedding", "index": index, "embedding": _vector(len(text))}
            for index, text in enumerate(json.loads(request.content)["input"])
        ]
        return httpx.Response(200, json={"object": "list", "data": items[::-1]})

    ollama.answer = answer
    monkeypatch.setenv("CODEGRAPH_DESKTOP", "1")
    monkeypatch.setenv("CODEGRAPH_LLAMA_URL", LLAMA_URL)
    monkeypatch.setenv("CODEGRAPH_LLAMA_TOKEN", "secret-token")
    monkeypatch.setenv("CODEGRAPH_LLAMA_DIGEST", f"sha256:{DIGEST}")
    return ollama


def test_desktop_uses_only_the_bundled_server(desktop) -> None:
    async def run():
        embedder = await get_local_embedder()
        return await embedder.documents(["one", "three"]), await embedder.queries(["one"])

    documents, queries = asyncio.run(run())

    assert _ratios(documents) == [3, 5]
    assert math.isclose(math.hypot(*queries[0]), 1)
    assert [(r.method, str(r.url)) for r in desktop.requests] == [
        ("GET", f"{LLAMA_URL}/health"),
        ("POST", f"{LLAMA_URL}/v1/embeddings"),
        ("POST", f"{LLAMA_URL}/v1/embeddings"),
    ]
    document, query = desktop.requests[1:]
    assert document.headers["authorization"] == "Bearer secret-token"
    assert json.loads(document.content) == {"model": "qwen", "input": ["one", "three"]}
    assert json.loads(query.content)["input"][0].startswith("Instruct: ")
    for options in desktop.client_options:
        assert options["trust_env"] is False and options["follow_redirects"] is False


@pytest.mark.parametrize("name, value", [
    ("URL", None), ("TOKEN", None), ("DIGEST", None),
    ("URL", "https://127.0.0.1:52011"), ("URL", "http://localhost:52011"),
    ("URL", "http://example.com:52011"), ("URL", "http://127.0.0.1:1@example.com"),
    ("URL", "http://127.0.0.1:52011/path"), ("URL", "http://127.0.0.1:52011\n"),
    ("URL", "http://127.0.0.1"), ("URL", "http://127.0.0.1:0"), ("URL", "http://127.0.0.1:65536"),
    ("TOKEN", ""), ("TOKEN", "a\r\nb"), ("DIGEST", "short"),
])
def test_desktop_refuses_a_bad_configuration(desktop, monkeypatch, name, value) -> None:
    if value is None:
        monkeypatch.delenv(f"CODEGRAPH_LLAMA_{name}")
    else:
        monkeypatch.setenv(f"CODEGRAPH_LLAMA_{name}", value)

    assert asyncio.run(get_local_embedder()) is None
    assert desktop.requests == []


@pytest.mark.parametrize("answer", FAILURES[:3] + [lambda request: httpx.Response(503)])
def test_desktop_never_falls_back_to_ollama(desktop, answer) -> None:
    desktop.answer = answer

    assert asyncio.run(get_local_embedder()) is None
    assert [str(r.url) for r in desktop.requests] == [f"{LLAMA_URL}/health"]


def test_developer_mode_ignores_the_bundled_server(desktop, monkeypatch) -> None:
    desktop.answer = None
    monkeypatch.setenv("CODEGRAPH_DESKTOP", "0")

    embedder = asyncio.run(get_local_embedder())

    assert embedder is not None and embedder.version.startswith("ollama/")
    assert [r.url.port for r in desktop.requests] == [11434]


@pytest.mark.parametrize("data", [
    None,
    ["text"],
    [{"embedding": _vector(1)}],
    [{"index": 1, "embedding": _vector(1)}],
    [{"index": 0}],
    [{"index": 0, "embedding": [1.0]}],
    [{"index": 0, "embedding": _vector(1)}, {"index": 0, "embedding": _vector(1)}],
    [{"index": 0, "embedding": _vector(1)}, {"index": 1, "embedding": _vector(1)}],
])
def test_an_invalid_bundled_server_answer_raises(desktop, data) -> None:
    desktop.answer = lambda request: httpx.Response(200, json={"data": data})
    embedder = LocalEmbedder(llama_runtime(LLAMA_URL, "secret-token", DIGEST))

    with pytest.raises(LocalEmbeddingError):
        asyncio.run(embedder.documents(["text"]))


def test_all_text_in_flight_to_the_bundled_server_fits_one_context(desktop) -> None:
    sizes = [9000, 10, 4000, 4000, 200] * 8
    texts = [f"{index:03}" + "x" * size for index, size in enumerate(sizes)]
    embedder = LocalEmbedder(llama_runtime(LLAMA_URL, "secret-token", DIGEST))

    vectors = asyncio.run(embedder.documents(texts))

    assert _ratios(vectors) == [min(len(text), MAX_INPUT_BYTES) for text in texts]
    assert desktop.most_active == 1
    for request in desktop.requests:
        inputs = json.loads(request.content)["input"]
        assert sum(len(text.encode()) + local.SPECIAL_TOKENS for text in inputs) <= 8192


def test_the_version_follows_the_bundled_build(monkeypatch) -> None:
    runtime = llama_runtime(LLAMA_URL, "secret-token", DIGEST)
    monkeypatch.setattr(local, "LLAMA_SEMANTICS", "pooling=last,normalize=l2,revision=2")

    newer = llama_runtime(LLAMA_URL, "secret-token", DIGEST)
    assert LocalEmbedder(newer).version != LocalEmbedder(runtime).version


def test_the_version_names_the_runtime_but_not_its_address_or_token() -> None:
    runtime = llama_runtime(LLAMA_URL, "secret-token", DIGEST)
    version = LocalEmbedder(runtime).version

    assert version.startswith(f"llama.cpp/qwen@{DIGEST}/1024/")
    assert version == LocalEmbedder(llama_runtime("http://127.0.0.1:9", "other", DIGEST)).version
    assert version != LocalEmbedder(ollama_runtime(DIGEST)).version
    assert "secret-token" not in repr(runtime)
