import asyncio
import logging

from app.ingestion.github_download import fetch_raw_file_content
from app.ingestion.graph_ingestion import apply_repository_changes
from app.parsing.parse_results import IdentifiedFile
from app.parsing.parser import CodeParser
from app.parsing.source_identity import identify_parsed_source
from app.webhooks.github_events import PushChangeSet


logger = logging.getLogger(__name__)
MAX_CONCURRENT_FILE_FETCHES = 8


async def process_push_change_set(change_set: PushChangeSet) -> None:
    """Apply a validated push change set after the webhook is acknowledged."""

    repository = change_set.repository
    modified_files = change_set.updated_paths
    logger.info(
        "Starting push processing for %s: %d updated and %d deleted source file(s)",
        repository.full_name,
        len(modified_files),
        len(change_set.deleted_paths),
    )

    try:
        code_parser = CodeParser()
        fetch_slots = asyncio.Semaphore(MAX_CONCURRENT_FILE_FETCHES)

        async def fetch_and_parse(file_path: str) -> IdentifiedFile:
            async with fetch_slots:
                source_code = await fetch_raw_file_content(
                    repository.owner,
                    repository.name,
                    file_path,
                    change_set.commit_sha,
                )
            parsed_source = await code_parser.parse_file(
                file_path, source_code.encode("utf-8")
            )
            return identify_parsed_source(
                parsed_source,
                repository=repository.full_name,
                file_path=file_path,
            )

        # One failed file abandons the push, so its remaining fetches are cancelled.
        async with asyncio.TaskGroup() as parsing:
            tasks = [
                parsing.create_task(fetch_and_parse(file_path))
                for file_path in modified_files
            ]
        parsed_files = [task.result() for task in tasks]
        logger.info(
            "Tree-sitter stage complete: parsed %d of %d changed file(s)",
            len(parsed_files),
            len(modified_files),
        )

        await apply_repository_changes(
            parsed_files,
            repo_name=repository.full_name,
            deleted_file_paths=change_set.deleted_paths,
        )
        logger.info(
            "Neo4j stage complete: persisted %d parsed file(s)",
            len(parsed_files),
        )
    except Exception:
        # BackgroundTasks execute after the response, so errors must be captured
        # and logged here rather than propagated back to the webhook sender.
        logger.exception(
            "Unexpected error while processing push for %s",
            repository.full_name,
        )
        return

    logger.info("Completed push processing for %s", repository.full_name)
