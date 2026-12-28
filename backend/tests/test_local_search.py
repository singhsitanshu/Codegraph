"""Local embeddings from ingestion to search, with a faked model and a live Neo4j."""

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import pytest
from neo4j import Driver

from app.agent.code_queries import fetch_locally_similar_functions
from app.agent.hybrid import search_code
from app.agent.search_candidates import Search, find_candidates
from app.agent.search_text import parse_queries
from app.agent.source_reading import SourceReading
from app.config import Settings, settings
from app.database.driver import close_neo4j_driver
from app.embeddings import local
from app.embeddings.constants import EMBEDDING_DIMENSIONS, LOCAL_EMBEDDING_DIMENSIONS
from app.graph.schema import initialize_database
from app.graph.view import fetch_graph_view
from app.graph.writer import delete_repository_graph
from app.ingestion.graph_ingestion import (
    apply_repository_changes,
    rebuild_repository_graph_with_progress,
)
from app.parsing.parser import CodeParser
from app.parsing.source_identity import identify_parsed_source


SESSIONS = "def revoke(token):\n    redis.delete(token)\n\n\ndef renew(token):\n    redis.touch(token)\n"
COUPONS = "def apply_coupon(total):\n    return total * 0.9\n"
LOG_OUT = "end a login"
"""Shares no word with the code, so only its meaning leads to ``revoke``."""

INCOMPLETE = "this repository has no complete local embeddings"
UNAVAILABLE = "the local model cannot be used now"
FAILED = "the local model failed"
OTHER_VERSION = "this repository was embedded by another version of the local model"


def _vector(text: str) -> list[float]:
    vector = [0.01] * LOCAL_EMBEDDING_DIMENSIONS
    lowered = text.lower()
    topic = 0 if "revoke" in lowered or "login" in lowered else 1 if "coupon" in lowered else 2
    vector[topic] = 1.0
    return vector


class FakeModel:
    """Stands in for Ollama; tests change what it offers and when it fails."""

    def __init__(self) -> None:
        self.version = "model-1"
        self.available = True
        self.documents_before_failure: int | None = None
        self.queries_fail = False
        self.embedded: list[str] = []

    async def get(self) -> "FakeModel | None":
        return self if self.available else None

    async def documents(self, texts: list[str]) -> list[list[float]]:
        left = self.documents_before_failure
        if left is not None and len(self.embedded) + len(texts) > left:
            raise local.LocalEmbeddingError("the model stopped")
        self.embedded += texts
        return [_vector(text) for text in texts]

    async def queries(self, texts: list[str]) -> list[list[float]]:
        if self.queries_fail:
            raise local.LocalEmbeddingError("the model stopped")
        return [_vector(text) for text in texts]


@pytest.fixture
def model(monkeypatch: pytest.MonkeyPatch) -> FakeModel:
    """Turn local embeddings on with a fake model."""

    fake = FakeModel()
    monkeypatch.setattr(settings, "ENABLE_LOCAL_EMBEDDINGS", True)
    monkeypatch.setattr(local, "get_local_embedder", fake.get)
    monkeypatch.setattr("app.ingestion.graph_ingestion.LOCAL_EMBEDDING_BATCH_SIZE", 1)
    return fake


class Repository:
    """One repository in Neo4j that a test ingests, pushes to and searches."""

    def __init__(self, driver: Driver) -> None:
        self.name = f"integration/local-{uuid4().hex}"
        self._driver = driver

    async def _parse(self, files: dict[str, str]):
        parser = CodeParser()
        return [
            identify_parsed_source(
                await parser.parse_file(path, source.encode()),
                repository=self.name,
                file_path=path,
            )
            for path, source in files.items()
        ]

    async def ingest(self, files: dict[str, str]) -> list[str]:
        return [
            update.status
            async for update in rebuild_repository_graph_with_progress(
                await self._parse(files), self.name, total_repo_tokens=1
            )
        ]

    async def push(self, files: dict[str, str], deleted: tuple[str, ...] = ()) -> None:
        await apply_repository_changes(await self._parse(files), self.name, list(deleted))

    async def find(self, question: str, note: str | None = None, **options) -> list[str]:
        """Return what was found, best first, after checking the reason to use only words."""

        queries, terms = parse_queries([question])
        search = Search(self.name, queries, terms, options.get("path"), include_tests=False)
        await find_candidates(search, None, local.get_local_embedder)
        assert search.notes == (
            []
            if note is None
            else [
                f"Search by meaning is unavailable: {note}. Only names and words were searched."
            ]
        )
        return [candidate.name for candidate in search.ranked(0)]

    def state(self) -> tuple[str | None, dict[str, str | None]]:
        """Return the version search may use, and the version of each function's vector."""

        with self._driver.session() as session:
            active = session.run(
                "MATCH (r:Repository {repo_name: $repo}) RETURN r.local_embedding_version AS v",
                repo=self.name,
            ).single(strict=True)["v"]
            rows = session.run(
                "MATCH (f:Function {repo_name: $repo}) RETURN f.name AS name, "
                "CASE WHEN f.local_embedding IS NOT NULL THEN f.local_embedding_version END AS v",
                repo=self.name,
            )
            return active, {row["name"]: row["v"] for row in rows}


@asynccontextmanager
async def _repositories(driver: Driver, count: int) -> AsyncIterator[list[Repository]]:
    repositories = [Repository(driver) for _ in range(count)]
    await initialize_database()
    try:
        with (
            patch("app.ingestion.graph_ingestion.run_leiden_clustering", new=AsyncMock()),
            patch("app.ingestion.graph_ingestion.label_and_store_communities", new=AsyncMock()),
        ):
            yield repositories
    finally:
        try:
            for repository in repositories:
                await delete_repository_graph(repository.name)
        finally:
            await close_neo4j_driver()


@pytest.fixture
def run(live_neo4j: Driver) -> Callable[..., None]:
    """Run a test body with ``count`` empty repositories."""

    def start(body: Callable[..., Awaitable[None]], count: int = 1) -> None:
        async def execute() -> None:
            async with _repositories(live_neo4j, count) as repositories:
                await body(*repositories)

        asyncio.run(execute())

    return start


def test_local_embeddings_are_the_default_outside_paid_mode(monkeypatch) -> None:
    monkeypatch.delenv("ENABLE_LOCAL_EMBEDDINGS")
    monkeypatch.delenv("ENABLE_PAID_API")

    assert Settings().use_local_embeddings is True
    assert Settings(ENABLE_PAID_API=True).use_local_embeddings is False
    assert Settings(ENABLE_LOCAL_EMBEDDINGS=False).use_local_embeddings is False


def test_the_index_has_the_length_of_the_models_vectors() -> None:
    assert LOCAL_EMBEDDING_DIMENSIONS == local.LOCAL_EMBEDDING_DIMENSIONS


def test_ingested_functions_are_found_by_meaning_and_by_words(model, run) -> None:
    async def body(repository: Repository) -> None:
        statuses = await repository.ingest({"sessions.py": SESSIONS, "coupons.py": COUPONS})

        assert [status for status in statuses if "locally" in status] == [
            f"Embedding functions locally ({count}/3)..." for count in range(4)
        ]
        assert repository.state() == (
            "model-1", dict.fromkeys(["revoke", "renew", "apply_coupon"], "model-1"),
        )
        assert (await repository.find(LOG_OUT))[0] == "revoke"
        assert (await repository.find("touching redis"))[0] == "renew"
        assert await repository.find(LOG_OUT, path="coupons.py") == ["apply_coupon"]
        assert "local_embedding" not in str(await fetch_graph_view(repository.name))

    run(body)


def test_search_code_tells_the_agent_when_it_matched_only_words(model, run) -> None:
    async def body(repository: Repository) -> None:
        await repository.ingest({"sessions.py": SESSIONS})
        found = await search_code(repository.name, [LOG_OUT], SourceReading())
        model.available = False
        missed = await search_code(repository.name, [LOG_OUT], SourceReading())

        assert "redis.delete(token)" in found and "unavailable" not in found
        assert UNAVAILABLE in missed and f'Nothing matches "{LOG_OUT}".' in missed

    run(body)


def test_a_push_embeds_only_what_it_changed(model, run) -> None:
    async def body(repository: Repository) -> None:
        await repository.ingest({"sessions.py": SESSIONS, "coupons.py": COUPONS})
        model.embedded.clear()

        await repository.push({"coupons.py": "def shipping():\n    pass\n"})

        (document,) = model.embedded
        assert "shipping" in document
        assert repository.state() == (
            "model-1", dict.fromkeys(["revoke", "renew", "shipping"], "model-1"),
        )
        await repository.push({}, deleted=("sessions.py",))
        assert repository.state() == ("model-1", {"shipping": "model-1"})
        assert "revoke" not in await repository.find(LOG_OUT)

    run(body)


def test_without_a_model_words_are_searched_until_a_later_push_embeds(model, run) -> None:
    async def body(repository: Repository) -> None:
        model.available = False
        statuses = await repository.ingest({"sessions.py": SESSIONS, "coupons.py": COUPONS})

        assert "Local embeddings are unavailable; search will match words only." in statuses
        assert repository.state()[0] is None
        assert await repository.find(LOG_OUT, INCOMPLETE) == []
        assert (await repository.find("touching redis", INCOMPLETE))[0] == "renew"

        model.available = True
        assert await repository.find(LOG_OUT, INCOMPLETE) == []
        await repository.push({"coupons.py": COUPONS})
        assert len(model.embedded) == 3
        assert (await repository.find(LOG_OUT))[0] == "revoke"

        model.available = False
        assert await repository.find(LOG_OUT, UNAVAILABLE) == []
        model.available, model.queries_fail = True, True
        assert await repository.find(LOG_OUT, FAILED) == []
        # A name that is found needs no search by meaning.
        assert await repository.find("revoke") == ["revoke"]

    run(body)


def test_partial_embeddings_are_never_searched(model, run) -> None:
    async def body(repository: Repository) -> None:
        files = {"sessions.py": SESSIONS, "coupons.py": COUPONS}
        model.documents_before_failure = 2
        statuses = await repository.ingest(files)

        assert "Local embedding stopped (2/3); search will match words only." in statuses
        assert statuses[-1] == "Completing transaction..."
        active, functions = repository.state()
        assert active is None
        assert sorted(filter(None, functions.values())) == ["model-1", "model-1"]
        assert await repository.find(LOG_OUT, INCOMPLETE) == []
        assert (
            await fetch_locally_similar_functions(
                repository.name, _vector(LOG_OUT), "model-1", None, 5
            )
            == []
        )

        # A failed push also withdraws embeddings that were complete before.
        model.documents_before_failure = None
        await repository.push({"coupons.py": COUPONS})
        assert repository.state()[0] == "model-1"
        model.documents_before_failure = 0
        await repository.push({"coupons.py": "def shipping():\n    pass\n"})
        assert repository.state() == (
            None, {"revoke": "model-1", "renew": "model-1", "shipping": None},
        )
        assert await repository.find(LOG_OUT, INCOMPLETE) == []

    run(body)


def test_another_model_version_is_not_compared_and_replaces_all_vectors(model, run) -> None:
    async def body(repository: Repository) -> None:
        await repository.ingest({"sessions.py": SESSIONS, "coupons.py": COUPONS})
        model.version = "model-2"
        assert await repository.find(LOG_OUT, OTHER_VERSION) == []
        assert (
            await fetch_locally_similar_functions(
                repository.name, _vector(LOG_OUT), "model-2", None, 5
            )
            == []
        )

        await repository.push({"coupons.py": COUPONS})
        assert repository.state() == (
            "model-2", dict.fromkeys(["revoke", "renew", "apply_coupon"], "model-2"),
        )
        assert (await repository.find(LOG_OUT))[0] == "revoke"

    run(body)


def test_repositories_are_compared_apart(model, run) -> None:
    async def body(first: Repository, second: Repository) -> None:
        await first.ingest({"coupons.py": COUPONS})
        await second.ingest({"sessions.py": SESSIONS})

        assert await first.find(LOG_OUT) == ["apply_coupon"]
        assert (await second.find(LOG_OUT))[0] == "revoke"

    run(body, count=2)


def test_changing_modes_never_searches_the_other_modes_vectors(model, run, monkeypatch) -> None:
    async def embed(texts: list[str]) -> list[list[float]]:
        return [[1.0] * EMBEDDING_DIMENSIONS for _ in texts]

    async def body(repository: Repository) -> None:
        await repository.ingest({"sessions.py": SESSIONS, "coupons.py": COUPONS})
        monkeypatch.setattr(settings, "ENABLE_LOCAL_EMBEDDINGS", False)
        await repository.push({"coupons.py": COUPONS})
        assert repository.state()[0] is None

        monkeypatch.setattr(settings, "ENABLE_LOCAL_EMBEDDINGS", True)
        monkeypatch.setattr(settings, "ENABLE_PAID_API", True)
        model.embedded.clear()
        with patch("app.ingestion.graph_ingestion.generate_embeddings", side_effect=embed) as paid:
            await repository.ingest({"sessions.py": SESSIONS})
            assert paid.await_count == 1 and model.embedded == []
            assert repository.state() == (None, {"revoke": None, "renew": None})

            monkeypatch.setattr(settings, "ENABLE_PAID_API", False)
            await repository.push({"sessions.py": SESSIONS})
            assert paid.await_count == 1
        assert repository.state() == ("model-1", {"revoke": "model-1", "renew": "model-1"})

    run(body)
