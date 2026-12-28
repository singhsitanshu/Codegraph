"""Which skips ``REQUIRE_LIVE_NEO4J=1`` turns into failures."""

import os
import subprocess
import sys
from pathlib import Path

import pytest


BACKEND = Path(__file__).resolve().parents[1]
CASES = """
import pytest

@pytest.fixture
def program():
    raise AssertionError("started without its files")

@pytest.mark.staged_app("STAGED_FOLDER")
def test_staged(program): pass

@pytest.mark.staged_app("PRESENT_FOLDER")
def test_staged_but_skipped(): pytest.skip("for another reason")

def test_database(live_neo4j): pass

@pytest.mark.skipif(True, reason="anything else")
def test_other(): pass
"""


@pytest.mark.parametrize(
    ("required", "expected"),
    [
        ("1", {"staged": "SKIPPED", "staged_but_skipped": "FAILED", "database": "ERROR", "other": "ERROR"}),
        ("", dict.fromkeys(("staged", "staged_but_skipped", "database", "other"), "SKIPPED")),
    ],
)
def test_only_missing_staged_programs_may_skip(
    tmp_path: Path, required: str, expected: dict[str, str]
) -> None:
    cases = tmp_path / "test_cases.py"
    cases.write_text(CASES)
    environment = {name: value for name, value in os.environ.items() if name != "STAGED_FOLDER"}

    result = subprocess.run(
        [
            sys.executable, "-m", "pytest", "-v", "--strict-markers", "-p", "no:cacheprovider",
            "-p", "tests.conftest", "-c", str(BACKEND / "pyproject.toml"), str(cases),
        ],
        cwd=BACKEND,
        env=environment
        | {
            "NEO4J_URI": "bolt://127.0.0.1:1",
            "REQUIRE_LIVE_NEO4J": required,
            "PRESENT_FOLDER": str(tmp_path),
        },
        capture_output=True,
        text=True,
    )  # fmt: skip

    outcomes = {
        line.split("::test_")[1].split()[0]: line.split("::test_")[1].split()[1]
        for line in result.stdout.splitlines()
        if "::test_" in line and "%]" in line
    }
    assert outcomes == expected, result.stdout + result.stderr
    assert result.returncode == (1 if required else 0)
