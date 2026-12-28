"""Function and query embeddings from a model served on this machine.

The desktop app (``CODEGRAPH_DESKTOP=1``) uses only the llama.cpp server it bundles
and starts; otherwise a developer's own Ollama is used. Neither replaces the other.
Requests only ever go to 127.0.0.1: no proxy, redirect or setting can send code
elsewhere. A model that is not there is unavailable and never downloaded.
"""

import asyncio
import hashlib
import json
import logging
import math
import os
import re
from dataclasses import dataclass, field
from typing import Any

import httpx

from app.embeddings.cache import read_embeddings, write_embeddings
from app.embeddings.constants import LOCAL_EMBEDDING_DIMENSIONS


logger = logging.getLogger(__name__)

OLLAMA_TAGS_URL = "http://127.0.0.1:11434/api/tags"
OLLAMA_EMBED_URL = "http://127.0.0.1:11434/api/embed"
OLLAMA_MODEL = "qwen3-embedding:0.6b"
LLAMA_MODEL = "qwen"

CONTEXT_TOKENS = 8192
MAX_INPUT_BYTES = 8000
"""Input limit. A token covers at least one byte, so this always fits the context."""
MAX_LABEL_BYTES = 1000
"""Limit of each of a function's name, signature and path, to leave room for code."""

MAX_REQUEST_TEXTS = 16
SPECIAL_TOKENS = 8
"""Allowance for the tokens a model adds around each text."""
LLAMA_SEMANTICS = "pooling=last,normalize=l2,revision=1"
"""How the bundled server turns text into a vector. Raise the revision with every
change of its llama.cpp build or flags, so that older vectors are not reused."""

PROBE_TIMEOUT = httpx.Timeout(3.0)
# A batch of long functions is slow without a GPU, and the first may load the model.
EMBED_TIMEOUT = httpx.Timeout(300.0, connect=3.0)

DOCUMENT_TEMPLATE = "Function: {name}\nSignature: {signature}\nFile: {path}\n\n{code}"
QUERY_TEMPLATE = (
    "Instruct: Given a question about a codebase, retrieve the functions whose "
    "code answers it\nQuery:{query}"
)

_DIGEST = re.compile(r"(?:sha256:)?([0-9a-f]{64})")
_LLAMA_URL = re.compile(r"http://127\.0\.0\.1:([1-9][0-9]{0,4})", re.ASCII)
_LLAMA_TOKEN = re.compile(r"[!-~]+")


class LocalEmbeddingError(RuntimeError):
    """The local model could not embed the given texts."""


@dataclass(frozen=True, slots=True)
class Runtime:
    """A local server with one exact model, and how to ask it for embeddings."""

    name: str
    digest: str
    embed_url: str
    request: dict[str, Any]
    """The request body, except for its ``input``."""
    concurrency: int
    """Requests sent at once by one embedder."""
    semantics: str = ""
    headers: dict[str, str] = field(default_factory=dict, repr=False)


def ollama_runtime(digest: str) -> Runtime:
    return Runtime(
        name="ollama",
        digest=digest,
        embed_url=OLLAMA_EMBED_URL,
        request={
            "model": OLLAMA_MODEL,
            "truncate": False,
            "dimensions": LOCAL_EMBEDDING_DIMENSIONS,
            "options": {"num_ctx": CONTEXT_TOKENS},
        },
        concurrency=2,
    )


def llama_runtime(url: str, token: str, digest: str) -> Runtime:
    return Runtime(
        name="llama.cpp",
        digest=digest,
        embed_url=f"{url}/v1/embeddings",
        request={"model": LLAMA_MODEL},
        # The server's texts may all share one context, which one request can fill.
        concurrency=1,
        semantics=LLAMA_SEMANTICS,
        headers={"Authorization": f"Bearer {token}"},
    )


def _clip(text: str, limit: int) -> str:
    """Return at most ``limit`` UTF-8 bytes of ``text``, without a split character."""

    encoded = text.encode("utf-8", errors="replace")
    return encoded[:limit].decode("utf-8", errors="ignore")


def document_text(function: dict[str, Any]) -> str:
    """Return the text embedded for a function: its name, signature, path and code."""

    return _clip(
        DOCUMENT_TEMPLATE.format(
            name=_clip(function["qualified_name"], MAX_LABEL_BYTES),
            signature=_clip(function.get("signature") or "", MAX_LABEL_BYTES),
            path=_clip(function["file_path"], MAX_LABEL_BYTES),
            code=function.get("raw_code") or "",
        ),
        MAX_INPUT_BYTES,
    )


def _client(timeout: httpx.Timeout) -> httpx.AsyncClient:
    return httpx.AsyncClient(timeout=timeout, trust_env=False, follow_redirects=False)


def _unit_vector(vector: Any) -> list[float]:
    """Return the vector scaled to length one, or raise if it is unusable."""

    if not isinstance(vector, list) or len(vector) != LOCAL_EMBEDDING_DIMENSIONS:
        raise LocalEmbeddingError("the local model returned an unexpected embedding dimension")
    if any(type(value) not in (int, float) for value in vector):
        raise LocalEmbeddingError("the local model returned a non-numeric embedding")
    try:
        length = math.hypot(*vector)
    except OverflowError:
        length = math.inf
    if not math.isfinite(length) or length == 0:
        raise LocalEmbeddingError("the local model returned a zero or non-finite embedding")
    return [value / length for value in vector]


def _request_batches(texts: list[str]) -> list[list[str]]:
    """Group the texts so that each request fits one context as a whole."""

    batches: list[list[str]] = []
    room = 0
    for text in texts:
        tokens = len(text.encode()) + SPECIAL_TOKENS
        if not batches or tokens > room or len(batches[-1]) == MAX_REQUEST_TEXTS:
            batches.append([])
            room = CONTEXT_TOKENS
        batches[-1].append(text)
        room -= tokens
    return batches


def _returned_vectors(body: Any) -> list[Any] | None:
    """Return the vectors of an Ollama or llama.cpp answer in input order."""

    if not isinstance(body, dict):
        return None
    if "data" not in body:
        vectors = body.get("embeddings")
        return vectors if isinstance(vectors, list) else None
    items = body["data"]
    if not isinstance(items, list) or not all(isinstance(item, dict) for item in items):
        return None
    by_index = {
        item["index"]: item.get("embedding")
        for item in items if type(item.get("index")) is int
    }
    if len(items) != len(by_index) or set(by_index) != set(range(len(items))):
        return None
    return [by_index[index] for index in range(len(items))]


class LocalEmbedder:
    """Embeds texts with the exact model of the runtime it was created for.

    Get one from :func:`get_local_embedder` for each ingestion or search, so that
    ``version`` follows a model that is replaced under the same name.
    """

    def __init__(self, runtime: Runtime) -> None:
        self._runtime = runtime
        recipe = json.dumps(
            [DOCUMENT_TEMPLATE, QUERY_TEMPLATE, LOCAL_EMBEDDING_DIMENSIONS,
             CONTEXT_TOKENS, MAX_INPUT_BYTES, MAX_LABEL_BYTES, runtime.semantics]
        )
        self.version: str = (
            f"{runtime.name}/{runtime.request['model']}@{runtime.digest}"
            f"/{LOCAL_EMBEDDING_DIMENSIONS}/{hashlib.sha256(recipe.encode()).hexdigest()[:16]}"
        )
        """Vectors are comparable only if they were made under the same version."""
        self._requests = asyncio.Semaphore(runtime.concurrency)

    async def documents(self, texts: list[str]) -> list[list[float]]:
        """Return a unit vector for each :func:`document_text`, reusing cached ones."""

        inputs = self._inputs(texts)
        unique = list(dict.fromkeys(inputs))
        if not unique:
            return []
        vectors = await asyncio.to_thread(
            read_embeddings, unique, self.version, LOCAL_EMBEDDING_DIMENSIONS
        )
        missing = [text for text in unique if text not in vectors]
        vectors.update(await self._embed(missing, cache=True))
        return [vectors[text] for text in inputs]

    async def queries(self, texts: list[str]) -> list[list[float]]:
        """Return a unit vector for each search query."""

        self._inputs(texts)
        inputs = self._inputs([QUERY_TEMPLATE.format(query=text) for text in texts])
        vectors = await self._embed(list(dict.fromkeys(inputs)), cache=False)
        return [vectors[text] for text in inputs]

    @staticmethod
    def _inputs(texts: list[str]) -> list[str]:
        if any(not text.strip() for text in texts):
            raise LocalEmbeddingError("embedding input text must not be blank")
        return [_clip(text, MAX_INPUT_BYTES) for text in texts]

    async def _embed(self, texts: list[str], *, cache: bool) -> dict[str, list[float]]:
        """Embed distinct texts; the first failed batch cancels the others."""

        if not texts:
            return {}
        async with _client(EMBED_TIMEOUT) as client:
            tasks = [
                asyncio.create_task(self._embed_batch(client, batch, cache))
                for batch in _request_batches(texts)
            ]
            try:
                batches = await asyncio.gather(*tasks)
            finally:
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
        return {text: vector for batch in batches for text, vector in batch.items()}

    async def _embed_batch(
        self, client: httpx.AsyncClient, texts: list[str], cache: bool
    ) -> dict[str, list[float]]:
        async with self._requests:
            try:
                response = await client.post(
                    self._runtime.embed_url,
                    headers=self._runtime.headers,
                    json={**self._runtime.request, "input": texts},
                )
                if response.status_code != 200:
                    raise LocalEmbeddingError(
                        f"{self._runtime.name} answered with HTTP {response.status_code}"
                    )
                body = response.json()
            except httpx.HTTPError as exc:
                raise LocalEmbeddingError(
                    f"{self._runtime.name} request failed: {type(exc).__name__}"
                ) from exc
            except ValueError as exc:
                raise LocalEmbeddingError("the local model returned invalid JSON") from exc
        embeddings = _returned_vectors(body)
        if embeddings is None or len(embeddings) != len(texts):
            raise LocalEmbeddingError("the local model returned an unexpected embedding count")
        vectors = {
            text: _unit_vector(vector)
            for text, vector in zip(texts, embeddings, strict=True)
        }
        if cache:
            await asyncio.to_thread(
                write_embeddings, vectors, self.version, LOCAL_EMBEDDING_DIMENSIONS
            )
        return vectors


def _installed_digest(body: Any) -> str | None:
    """Return the digest of the exact model in an ``/api/tags`` answer."""

    models = body.get("models") if isinstance(body, dict) else None
    for model in models if isinstance(models, list) else []:
        if not isinstance(model, dict) or model.get("name") != OLLAMA_MODEL:
            continue
        # Ollama lists cloud models too, and forwards their requests off the machine.
        if model.get("remote_host") or model.get("remote_model"):
            return None
        digest = model.get("digest")
        match = _DIGEST.fullmatch(digest) if isinstance(digest, str) else None
        return match[1] if match else None
    return None


async def _find_ollama() -> Runtime | None:
    async with _client(PROBE_TIMEOUT) as client:
        response = await client.get(OLLAMA_TAGS_URL)
    digest = _installed_digest(response.json()) if response.status_code == 200 else None
    return ollama_runtime(digest) if digest else None


async def _find_llama() -> Runtime | None:
    """Return the bundled server that the desktop app started, once it is ready."""

    url = _LLAMA_URL.fullmatch(os.environ.get("CODEGRAPH_LLAMA_URL", ""))
    token = _LLAMA_TOKEN.fullmatch(os.environ.get("CODEGRAPH_LLAMA_TOKEN", ""))
    digest = _DIGEST.fullmatch(os.environ.get("CODEGRAPH_LLAMA_DIGEST", ""))
    if not (url and token and digest) or int(url[1]) > 65535:
        return None
    async with _client(PROBE_TIMEOUT) as client:
        response = await client.get(f"{url[0]}/health")
    if response.status_code != 200:
        return None
    return llama_runtime(url[0], token[0], digest[1])


async def get_local_embedder() -> LocalEmbedder | None:
    """Return an embedder, or ``None`` if this machine's runtime is not available."""

    desktop = os.environ.get("CODEGRAPH_DESKTOP") == "1"
    try:
        runtime = await (_find_llama() if desktop else _find_ollama())
    except (httpx.HTTPError, ValueError) as exc:
        logger.info("Local embeddings unavailable: %s", type(exc).__name__)
        return None
    if runtime is None:
        logger.info(
            "Local embeddings unavailable: %s",
            "the bundled model is not ready" if desktop else f"{OLLAMA_MODEL} is not installed",
        )
        return None
    return LocalEmbedder(runtime)
