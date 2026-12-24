"""Command-line ingestion of a local checkout, with the graph writer mocked."""

import asyncio
from collections.abc import Iterator
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

import ingest_local_repo


@pytest.fixture
def ingest() -> Iterator[AsyncMock]:
    with (
        patch.object(ingest_local_repo, "rebuild_repository_graph", new=AsyncMock()) as writer,
        patch("app.parsing.batch_parsing.count_tokens", return_value=17),
    ):
        yield writer


def _run(path: Path, repository: str = "example/project") -> int:
    return asyncio.run(ingest_local_repo.main([str(path), repository]))


def test_rebuilds_the_graph_from_discovered_sources(tmp_path: Path, ingest: AsyncMock) -> None:
    for name in ("src/app.py", "src/client.go", "node_modules/dep.js", "notes.txt"):
        file = tmp_path / name
        file.parent.mkdir(exist_ok=True)
        file.write_text("")

    assert _run(tmp_path) == 0

    [files] = ingest.await_args.args
    assert [file.file_path for file in files] == ["src/app.py", "src/client.go"]
    assert {file.repository for file in files} == {"example/project"}
    assert ingest.await_args.kwargs["repo_name"] == "example/project"
    assert ingest.await_args.kwargs["total_repo_tokens"] == 34


def test_unparseable_file_aborts_before_writing(
    tmp_path: Path, ingest: AsyncMock, capsys: pytest.CaptureFixture[str]
) -> None:
    (tmp_path / "good.py").write_text("")
    (tmp_path / "broken.py").symlink_to(tmp_path / "missing.py")

    assert _run(tmp_path) == 1

    ingest.assert_not_awaited()
    assert "could not be parsed" in capsys.readouterr().err


@pytest.mark.parametrize("name", ["missing", "."])
def test_missing_or_empty_directory_fails(tmp_path: Path, ingest: AsyncMock, name: str) -> None:
    assert _run(tmp_path / name) == 1
    ingest.assert_not_awaited()


def test_invalid_repository_name_is_a_usage_error(tmp_path: Path, ingest: AsyncMock) -> None:
    with pytest.raises(SystemExit) as error:
        _run(tmp_path, "not-a-repository")

    assert error.value.code == 2
    ingest.assert_not_awaited()
