"""Shared support for tests that need a live Neo4j.

Those tests skip when no database is reachable. Set ``REQUIRE_LIVE_NEO4J=1``,
as CI does, to report every skipped test as a failure instead.
"""

import os
from collections.abc import Generator, Iterator

import pytest
from neo4j import Driver, GraphDatabase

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
