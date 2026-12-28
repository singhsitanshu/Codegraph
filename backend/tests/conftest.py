"""Shared test support: isolated settings and access to a live Neo4j.

Tests never read ``backend/.env``. Those that need a database use the ``NEO4J_*``
environment variables, which default to an address nothing listens on, and skip
when it is unreachable. Set ``REQUIRE_LIVE_NEO4J=1``, as CI does, to report every
skipped test as a failure instead.
"""

import os
from collections.abc import Generator, Iterator

import pytest
from neo4j import Driver, GraphDatabase


# Applied before the first import of ``app``, whose settings load on import, and
# inherited by the interpreters that tests start.
os.environ["SETTINGS_ENV_FILE"] = ""
os.environ["ENABLE_PAID_API"] = "false"
os.environ["ENABLE_LOCAL_EMBEDDINGS"] = "false"
os.environ["GITHUB_WEBHOOK_SECRET"] = ""
os.environ["GITHUB_TOKEN"] = ""
os.environ["ANTHROPIC_API_KEY"] = ""
os.environ["OPENAI_API_KEY"] = ""
os.environ.setdefault("NEO4J_URI", "bolt://127.0.0.1:1")
os.environ.setdefault("NEO4J_USER", "neo4j")
os.environ.setdefault("NEO4J_PASSWORD", "")

from app.config import settings


@pytest.hookimpl(wrapper=True)
def pytest_runtest_makereport() -> Generator[None, pytest.TestReport, pytest.TestReport]:
    report = yield
    if (
        os.getenv("REQUIRE_LIVE_NEO4J") == "1"
        and report.skipped
        and not hasattr(report, "wasxfail")
    ):
        report.outcome = "failed"
        report.longrepr = f"Skipped although REQUIRE_LIVE_NEO4J=1: {report.longrepr}"
    return report


@pytest.fixture(autouse=True)
def _paid_api_is_off(monkeypatch: pytest.MonkeyPatch) -> None:
    """Run every test with the shipped default, whatever an earlier test left."""

    monkeypatch.setattr(settings, "ENABLE_PAID_API", False)


@pytest.fixture(autouse=True)
def _local_embeddings_are_off(monkeypatch: pytest.MonkeyPatch) -> None:
    """Never look for a model on the developer's machine; tests that need one fake it."""

    monkeypatch.setattr(settings, "ENABLE_LOCAL_EMBEDDINGS", False)


@pytest.fixture
def paid_api(_paid_api_is_off: None, monkeypatch: pytest.MonkeyPatch) -> None:
    """Opt one test into the paid features, whose providers it must fake."""

    monkeypatch.setattr(settings, "ENABLE_PAID_API", True)


@pytest.fixture
def live_neo4j() -> Iterator[Driver]:
    """Yield a sync driver to the configured Neo4j, or skip when unreachable.

    The application itself only runs an async driver; tests use this separate
    driver to arrange and inspect graph state around the code under test.
    """

    driver = GraphDatabase.driver(
        settings.NEO4J_URI,
        auth=(settings.NEO4J_USER, settings.NEO4J_PASSWORD),
        connection_timeout=5.0,
        connection_acquisition_timeout=5.0,
    )
    try:
        try:
            driver.verify_connectivity()
        except Exception:
            pytest.skip(
                "Neo4j is unavailable; integration tests require a live database"
            )
        yield driver
    finally:
        driver.close()
