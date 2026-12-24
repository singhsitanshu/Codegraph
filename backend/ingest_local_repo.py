"""Rebuild one repository's code graph from a local checkout.

Usage: python ingest_local_repo.py <path> <owner/repository>
"""

import argparse
import asyncio
import sys
from pathlib import Path

from app.database.driver import close_neo4j_driver
from app.ingestion.graph_ingestion import rebuild_repository_graph
from app.ingestion.repository_ingestion import identify_repository_files
from app.ingestion.source_discovery import discover_repository_source_files
from app.parsing.batch_parsing import parse_changed_files
from app.repositories.names import normalize_repository_name


async def ingest_local_repository(path: Path, repo_name: str) -> int:
    """Replace ``repo_name``'s graph with the sources in ``path``; return the file count."""

    if not path.is_dir():
        raise NotADirectoryError(f"Repository directory does not exist: {path}")
    source_files = discover_repository_source_files(path)
    if not source_files:
        raise RuntimeError(f"No supported source files found in {path}")

    batch = await parse_changed_files(source_files)
    if len(batch.files) != len(source_files):
        raise RuntimeError("A supported source file could not be parsed")

    await rebuild_repository_graph(
        identify_repository_files(batch.files, path, repo_name),
        repo_name=repo_name,
        total_repo_tokens=batch.source_tokens,
    )
    return len(source_files)


def _repository_name(value: str) -> str:
    """Report an invalid name as a usage error with its reason."""

    try:
        return normalize_repository_name(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("must use the 'owner/repository' format") from exc


async def main(argv: list[str] | None = None) -> int:
    """Run ingestion and return a shell-compatible status code."""

    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("path", type=Path, help="local repository checkout")
    parser.add_argument("repository", type=_repository_name, help="owner/repository graph name")
    arguments = parser.parse_args(argv)

    try:
        file_count = await ingest_local_repository(arguments.path, arguments.repository)
    except Exception as exc:
        print(f"Ingestion failed: {exc}", file=sys.stderr)
        return 1
    finally:
        await close_neo4j_driver()
    print(f"Ingested {file_count} files into {arguments.repository}")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
