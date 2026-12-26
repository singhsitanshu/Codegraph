"""Focused tests for repository URL parsing and on-demand ingestion."""

import asyncio
import io
import json
import zipfile
from contextlib import aclosing, asynccontextmanager
from pathlib import Path
from threading import Event, get_ident
from unittest.mock import AsyncMock, MagicMock, Mock, patch

import pytest
from anyio import CancelScope
from fastapi.testclient import TestClient
from neo4j.exceptions import ServiceUnavailable

from app.ingestion import graph_ingestion, repository_ingestion
from app.ingestion.github_download import download_and_extract_repo
from app.ingestion.graph_ingestion import IngestionProgress
from app.ingestion.source_discovery import discover_repository_source_files
from app.main import app
from app.parsing.parse_results import (
    IdentifiedFile,
    ParsedFileProgress,
    ParsedSource,
)
from app.repositories.names import GitHubRepository


def _fake_download(extracted_root: Path, released: list[tuple[str, str]]):
    """Stand in for the download scope and record when it is released."""

    @asynccontextmanager
    async def download(owner: str, name: str):
        try:
            yield extracted_root
        finally:
            released.append((owner, name))

    return download


def test_parse_github_repository_url() -> None:
    assert GitHubRepository.from_url(
        " https://github.com/psf/requests.git/ "
    ) == GitHubRepository(owner="psf", name="requests")


@pytest.mark.parametrize(
    "url",
    [
        "http://github.com/psf/requests",
        "https://github.com/psf",
        "https://github.com/psf/requests/tree/main",
    ],
)
def test_parse_github_repository_url_rejects_non_repository_urls(url: str) -> None:
    with pytest.raises(ValueError):
        GitHubRepository.from_url(url)


def test_repository_discovery_includes_every_supported_language(
    tmp_path: Path,
) -> None:
    supported_names = {
        "module.py",
        "client.js",
        "component.jsx",
        "types.ts",
        "view.tsx",
        "server.go",
        "Client.java",
    }
    for file_name in [*supported_names, "README.md"]:
        (tmp_path / file_name).write_text("", encoding="utf-8")

    discovered = discover_repository_source_files(tmp_path)

    assert {Path(file_path).name for file_path in discovered} == supported_names


def test_ingest_repository_uses_relative_paths_and_always_cleans_up(
    tmp_path: Path,
) -> None:
    repository_root = tmp_path / "downloaded-root"
    source_path = repository_root / "src" / "example.py"
    source_path.parent.mkdir(parents=True)
    source_path.write_text("def example():\n    return 1\n", encoding="utf-8")

    parsed_source = ParsedSource(
        file_path=str(source_path),
        language="python",
        defined_classes=(),
        functions=(),
        declarations=(),
        unattributed_calls=(),
        outgoing_calls=(),
        source_text="def example(): ...\n",
    )
    released: list[tuple[str, str]] = []
    save_calls = []
    loop_thread = None
    identify_thread = None
    identify_files = repository_ingestion.identify_repository_files

    async def parse_with_progress(_file_paths: list[str]):
        nonlocal loop_thread
        loop_thread = get_ident()
        yield ParsedFileProgress(
            index=0,
            processed=1,
            total=1,
            source_tokens=23,
            result=parsed_source,
        )

    def identify(*args, **kwargs):
        nonlocal identify_thread
        identify_thread = get_ident()
        return identify_files(*args, **kwargs)

    async def save_with_progress(*args, **kwargs):
        save_calls.append((args, kwargs))
        yield IngestionProgress("Pass 1: Creating Files...", 86)
        yield IngestionProgress("Pass 2: Creating Functions...", 90)
        yield IngestionProgress("Pass 3: Mapping Dependencies...", 94)
        yield IngestionProgress(
            "Detecting architectural communities...",
            97,
        )
        yield IngestionProgress(
            "Labeling architectural communities...",
            98,
        )
        yield IngestionProgress("Completing transaction...", 99)

    with (
        patch(
            "app.ingestion.repository_ingestion.download_and_extract_repo",
            new=_fake_download(repository_root, released),
        ),
        patch(
            "app.ingestion.repository_ingestion.parse_changed_files_with_progress",
            new=parse_with_progress,
        ),
        patch.object(repository_ingestion, "identify_repository_files", new=identify),
        patch(
            "app.ingestion.repository_ingestion.rebuild_repository_graph_with_progress",
            new=save_with_progress,
        ),
    ):
        response = TestClient(app).post(
            "/api/ingest-repo",
            json={"url": "https://github.com/psf/requests"},
        )

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("application/x-ndjson")
    progress_records = [
        json.loads(line) for line in response.text.splitlines()
    ]
    assert [record["progress"] for record in progress_records] == [
        10,
        20,
        80,
        85,
        86,
        90,
        94,
        97,
        98,
        99,
        100,
    ]
    assert progress_records[-1] == {
        "status": "Repository ingestion complete.",
        "progress": 100,
        "repo_name": "psf/requests",
        "total_repo_tokens": 23,
    }
    assert save_calls == [
        (
            (
                [
                    IdentifiedFile(
                        repository="psf/requests",
                        file_path="src/example.py",
                        language="python",
                        functions=(),
                        source_text="def example(): ...\n",
                    )
                ],
            ),
            {
                "repo_name": "psf/requests",
                "total_repo_tokens": 23,
            },
        )
    ]
    assert released == [("psf", "requests")]
    assert loop_thread is not None
    assert identify_thread is not None and identify_thread != loop_thread


def test_ingest_repository_rejects_non_github_url() -> None:
    download = AsyncMock()
    with patch("app.ingestion.repository_ingestion.download_and_extract_repo", new=download):
        response = TestClient(app).post(
            "/api/ingest-repo",
            json={"url": "https://example.com/psf/requests"},
        )

    assert response.status_code == 422
    assert response.json()["detail"][0]["loc"] == ["body", "url"]
    download.assert_not_awaited()


def test_full_ingest_does_not_replace_graph_after_parse_failure(tmp_path: Path) -> None:
    source_path = tmp_path / "broken.py"
    source_path.write_text("def f(): pass\n", encoding="utf-8")

    async def failed_parse(_paths: list[str]):
        yield ParsedFileProgress(
            index=0, processed=1, total=1, source_tokens=0, result=None
        )

    save = Mock()
    released: list[tuple[str, str]] = []
    with (
        patch("app.ingestion.repository_ingestion.download_and_extract_repo", new=_fake_download(tmp_path, released)),
        patch("app.ingestion.repository_ingestion.parse_changed_files_with_progress", new=failed_parse),
        patch("app.ingestion.repository_ingestion.rebuild_repository_graph_with_progress", new=save),
    ):
        response = TestClient(app).post(
            "/api/ingest-repo", json={"url": "https://github.com/psf/requests"}
        )

    records = [json.loads(line) for line in response.text.splitlines()]
    assert records[-1]["status"] == "Repository ingestion failed."
    assert "could not be parsed" in records[-1]["error"]
    save.assert_not_called()
    assert released == [("psf", "requests")]


def test_neo4j_failure_ends_the_stream_with_a_failure_record(tmp_path: Path) -> None:
    source_path = tmp_path / "app.py"
    source_path.write_text("def f():\n    pass\n", encoding="utf-8")
    parsed_source = ParsedSource(
        file_path=str(source_path),
        language="python",
        defined_classes=(),
        functions=(),
        declarations=(),
        unattributed_calls=(),
        outgoing_calls=(),
        source_text="def example(): ...\n",
    )

    async def parse(_paths: list[str]):
        yield ParsedFileProgress(
            index=0, processed=1, total=1, source_tokens=4, result=parsed_source
        )

    async def unavailable_database(*_args, **_kwargs):
        yield IngestionProgress("Pass 1: Creating Files...", 86)
        raise ServiceUnavailable("connection refused")

    released: list[tuple[str, str]] = []
    with (
        patch(
            "app.ingestion.repository_ingestion.download_and_extract_repo",
            new=_fake_download(tmp_path, released),
        ),
        patch(
            "app.ingestion.repository_ingestion.parse_changed_files_with_progress",
            new=parse,
        ),
        patch(
            "app.ingestion.repository_ingestion.rebuild_repository_graph_with_progress",
            new=unavailable_database,
        ),
    ):
        response = TestClient(app).post(
            "/api/ingest-repo", json={"url": "https://github.com/psf/requests"}
        )

    records = [json.loads(line) for line in response.text.splitlines()]
    assert records[-1] == {
        "status": "Repository ingestion failed.",
        "progress": 86,
        "error": "Neo4j is unavailable during repository ingestion",
    }
    assert released == [("psf", "requests")]


def test_identification_exception_reaches_ingestion_error_handler(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    error = ValueError("invalid repository path")
    released: list[tuple[str, str]] = []
    repository = GitHubRepository("psf", "requests")

    async def ingest():
        return [
            event async for event in repository_ingestion.ingest_github_repository(repository)
        ]

    with (
        patch.object(
            repository_ingestion,
            "download_and_extract_repo",
            new=_fake_download(tmp_path, released),
        ),
        patch.object(repository_ingestion, "identify_repository_files", side_effect=error),
        patch.object(repository_ingestion, "rebuild_repository_graph_with_progress") as rebuild,
    ):
        events = asyncio.run(ingest())

    assert events[-1] == repository_ingestion.IngestionFailed(
        events[-2].progress, "GitHub repository download or extraction failed"
    )
    assert any(record.args and record.args[-1] is error for record in caplog.records)
    assert released == [("psf", "requests")]
    rebuild.assert_not_called()


def test_full_graph_record_build_runs_off_loop_and_preserves_exceptions() -> None:
    extract_records = graph_ingestion.extract_graph_records
    error = RuntimeError("call resolution failed")

    async def rebuild() -> None:
        loop_thread = get_ident()

        def extract(*args):
            assert get_ident() != loop_thread
            return extract_records(*args)

        def resolve(*_args):
            assert get_ident() != loop_thread
            raise error

        with (
            patch.object(graph_ingestion, "extract_graph_records", side_effect=extract),
            patch.object(graph_ingestion, "resolve_calls", side_effect=resolve),
            patch.object(graph_ingestion, "open_repository_graph_writer") as writer,
            pytest.raises(RuntimeError) as caught,
        ):
            await graph_ingestion.rebuild_repository_graph([], "psf/requests", 0)

        assert caught.value is error
        writer.assert_not_called()

    asyncio.run(rebuild())


def _archive_client(*entries: tuple[str, str]) -> MagicMock:
    archive_buffer = io.BytesIO()
    with zipfile.ZipFile(archive_buffer, mode="w") as archive:
        for name, content in entries:
            archive.writestr(name, content)

    archive_response = Mock(content=archive_buffer.getvalue())
    archive_response.raise_for_status = Mock()
    client = MagicMock()
    client.get = AsyncMock(return_value=archive_response)
    client_context = MagicMock()
    client_context.__aenter__ = AsyncMock(return_value=client)
    client_context.__aexit__ = AsyncMock(return_value=None)
    return client_context


def test_downloaded_repository_lives_for_the_download_scope() -> None:
    client_context = _archive_client(
        ("psf-requests-sha/src/example.py", "def example(): pass\n")
    )

    async def download() -> Path:
        async with download_and_extract_repo("psf", "requests") as extracted_root:
            assert (extracted_root / "src" / "example.py").is_file()
            return extracted_root

    with patch(
        "app.ingestion.github_download.httpx.AsyncClient",
        return_value=client_context,
    ):
        extracted_root = asyncio.run(download())

    client = client_context.__aenter__.return_value
    client.get.assert_awaited_once_with(
        "https://api.github.com/repos/psf/requests/zipball",
    )
    assert not extracted_root.parent.exists()


def test_downloaded_repository_is_removed_when_the_scope_fails() -> None:
    client_context = _archive_client(
        ("psf-requests-sha/src/example.py", "def example(): pass\n")
    )
    extracted_roots: list[Path] = []

    error = RuntimeError("ingestion failed")

    async def download() -> None:
        async with download_and_extract_repo("psf", "requests") as extracted_root:
            extracted_roots.append(extracted_root)
            raise error

    with (
        patch(
            "app.ingestion.github_download.httpx.AsyncClient",
            return_value=client_context,
        ),
        pytest.raises(RuntimeError) as caught,
    ):
        asyncio.run(download())

    assert caught.value is error
    assert not extracted_roots[0].parent.exists()


async def _reached(started: asyncio.Event, task: asyncio.Task) -> None:
    """Wait for a worker to start, reporting an ingestion that ends before it does."""

    waiter = asyncio.create_task(started.wait())
    await asyncio.wait((waiter, task), return_when=asyncio.FIRST_COMPLETED)
    if not waiter.done():
        waiter.cancel()
        pytest.fail(f"ingestion ended early: {task!r}")


@pytest.mark.parametrize("cancellation", ["task", "scope", "shutdown"])
@pytest.mark.parametrize("stage", ["discover", "read", "identify"])
def test_cancelled_ingestion_drains_its_worker_before_removing_checkout(
    stage: str,
    cancellation: str,
) -> None:
    source = b"def example(): pass\n"
    client_context = _archive_client(("psf-requests-sha/src/example.py", source.decode()))
    repository = GitHubRepository("psf", "requests")
    owner, name = {
        "discover": (repository_ingestion, "discover_repository_source_files"),
        "read": (Path, "read_bytes"),
        "identify": (repository_ingestion, "identify_repository_files"),
    }[stage]
    work = getattr(owner, name)

    async def scenario() -> None:
        loop = asyncio.get_running_loop()
        started = asyncio.Event()
        release = Event()
        checkouts: list[Path] = []
        sources_after_cancellation: list[bytes] = []
        scope = CancelScope()

        def blocked_work(*args, **kwargs):
            path = args[1] if stage == "identify" else args[0]
            source_file = path if stage == "read" else path / "src" / "example.py"
            checkouts.append(source_file.parents[2])
            loop.call_soon_threadsafe(started.set)
            assert release.wait(10)
            with source_file.open("rb") as opened:
                sources_after_cancellation.append(opened.read())
            return work(*args, **kwargs)

        async def consume() -> None:
            with scope:
                async with aclosing(
                    repository_ingestion.ingest_github_repository(repository)
                ) as events:
                    async for _ in events:
                        pass

        with (
            patch("app.ingestion.github_download.httpx.AsyncClient", return_value=client_context),
            patch("app.parsing.batch_parsing.count_tokens", return_value=4),
            patch.object(owner, name, new=blocked_work),
            patch.object(repository_ingestion, "rebuild_repository_graph_with_progress") as rebuild,
        ):
            task = asyncio.create_task(consume())
            try:
                await _reached(started, task)
                if cancellation == "scope":
                    scope.cancel()
                elif cancellation == "shutdown":
                    # Loop shutdown cancels every task, including any worker task.
                    for pending in asyncio.all_tasks() - {asyncio.current_task()}:
                        pending.cancel("client disconnected")
                else:
                    task.cancel("client disconnected")
                await asyncio.sleep(0.05)
                if cancellation == "shutdown":
                    task.cancel("client disconnected again")
                    await asyncio.sleep(0.05)
                assert checkouts[0].exists()
                assert not task.done()
            finally:
                release.set()

            if cancellation == "scope":
                await task
                assert scope.cancelled_caught
            else:
                with pytest.raises(asyncio.CancelledError, match="client disconnected"):
                    await task

        assert sources_after_cancellation == [source]
        assert not checkouts[0].exists()
        rebuild.assert_not_called()

    asyncio.run(asyncio.wait_for(scenario(), 20))


def test_ingestion_closed_while_parsing_drains_reads_before_removing_checkout() -> None:
    client_context = _archive_client(
        ("psf-requests-sha/first.py", "def first(): pass\n"),
        ("psf-requests-sha/second.py", "def second(): pass\n"),
    )
    repository = GitHubRepository("psf", "requests")
    read_bytes = Path.read_bytes

    async def scenario() -> None:
        loop = asyncio.get_running_loop()
        started = asyncio.Event()
        release = Event()
        checkouts: list[Path] = []
        completed_reads: list[bytes] = []

        def read(path: Path) -> bytes:
            if path.name == "second.py":
                checkouts.append(path.parents[1])
                loop.call_soon_threadsafe(started.set)
                assert release.wait(10)
                completed_reads.append(read_bytes(path))
            return read_bytes(path)

        with (
            patch("app.ingestion.github_download.httpx.AsyncClient", return_value=client_context),
            patch("app.parsing.batch_parsing.count_tokens", return_value=4),
            patch.object(Path, "read_bytes", new=read),
        ):
            events = repository_ingestion.ingest_github_repository(repository)
            async for event in events:
                if event.status == "Parsing files (1/2)...":
                    break
            await started.wait()
            closing = asyncio.create_task(events.aclose())
            try:
                await asyncio.sleep(0.05)
                assert checkouts[0].exists()
                assert not closing.done()
            finally:
                release.set()
            await closing

        assert completed_reads == [b"def second(): pass\n"]
        assert not checkouts[0].exists()

    asyncio.run(asyncio.wait_for(scenario(), 20))
