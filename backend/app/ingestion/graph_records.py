"""Graph records derived from identified source files.

Identified files are flattened into the File and Function records the graph
stores, and each function's calls are resolved to the definitions they refer
to. Records are plain dicts shaped like the persistence layer's query
parameters; nothing here touches the database.
"""

import logging
from collections.abc import Iterable, Mapping
from typing import Any

from app.ingestion.call_resolution import CallResolver
from app.parsing.parse_results import CallSite, IdentifiedFile, IdentifiedFunction
from app.parsing.symbols.records import FileSymbols


logger = logging.getLogger(__name__)


def _function_record(
    function: IdentifiedFunction,
    parsed_file: IdentifiedFile,
) -> dict[str, Any]:
    """Build one persisted Function record keyed by its CG-002A identity."""

    return {
        "entity_id": function.entity_id,
        "name": function.name,
        "qualified_name": function.qualified_name,
        "file_path": parsed_file.file_path,
        "language": parsed_file.language,
        "signature": function.signature,
        "definition_discriminator": function.definition_discriminator,
        "start_line": function.start_line,
        "end_line": function.end_line,
        "start_column": function.start_column,
        "end_column": function.end_column,
        "raw_code": function.raw_code,
    }


def extract_graph_records(
    parsed_files: list[IdentifiedFile],
    repo_name: str,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, list[CallSite]]]:
    """Flatten identified files into File records, Function records, and calls.

    A File record holds the file's path, source and symbols. The third value maps
    each caller ``entity_id`` to the calls the parser attributed to that
    function's body, in source order.
    """

    files: list[dict[str, Any]] = []
    functions: list[dict[str, Any]] = []
    function_calls: dict[str, list[CallSite]] = {}
    seen_files: set[str] = set()

    for parsed_file in parsed_files:
        if parsed_file.repository != repo_name:
            raise ValueError(
                f"{parsed_file.file_path} was identified for repository "
                f"{parsed_file.repository!r}, not {repo_name!r}"
            )
        if parsed_file.file_path not in seen_files:
            seen_files.add(parsed_file.file_path)
            files.append(
                {
                    "path": parsed_file.file_path,
                    "source_text": parsed_file.source_text,
                    "symbols": parsed_file.symbols,
                }
            )

        for function in parsed_file.functions:
            if function.entity_id in function_calls:
                logger.warning(
                    "Skipping duplicate function identity %s in %s",
                    function.qualified_name,
                    parsed_file.file_path,
                )
                continue
            functions.append(_function_record(function, parsed_file))
            function_calls[function.entity_id] = list(function.calls)

    return files, functions, function_calls


def extract_variable_records(
    parsed_files: list[IdentifiedFile],
) -> list[dict[str, Any]]:
    """Flatten the module variables and class attributes of identified files."""

    # A file given twice repeats its identities; one record of each is enough.
    records = {
        variable.entity_id: {
            "entity_id": variable.entity_id,
            "name": variable.name,
            "qualified_name": variable.qualified_name,
            "kind": variable.kind,
            "file_path": parsed_file.file_path,
            "language": parsed_file.language,
            "start_line": variable.start_line,
            "end_line": variable.end_line,
            "start_column": variable.start_column,
            "end_column": variable.end_column,
            "raw_code": variable.raw_code,
        }
        for parsed_file in parsed_files
        for variable in parsed_file.variables
    }
    return list(records.values())


def resolve_calls(
    functions: list[dict[str, Any]],
    function_calls: dict[str, list[CallSite]],
    definitions: Iterable[dict[str, Any]],
    files: Iterable[dict[str, Any]] | Mapping[str, FileSymbols],
    repo_name: str,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, list[str]]]:
    """Map calls to Function IDs where the syntax proves which one is meant.

    ``definitions`` and ``files`` include targets outside the changed files.
    ``files`` can also provide symbols by path. Calls without a known target
    become external. Calls with several possible targets are marked ambiguous.
    """

    symbols = (
        files
        if isinstance(files, Mapping)
        else {file["path"]: file["symbols"] for file in files}
    )
    resolver = CallResolver(symbols, definitions, repo_name)
    internal: dict[tuple[str, str], dict[str, Any]] = {}
    external: dict[tuple[str, str], dict[str, Any]] = {}
    ambiguous: dict[str, list[str]] = {}
    for caller in functions:
        caller_id = caller["entity_id"]
        for call in function_calls.get(caller_id, []):
            name = call.name
            matches, resolution = resolver.resolve(caller["file_path"], call)
            if len(matches) > 1:
                names = ambiguous.setdefault(caller_id, [])
                if name not in names:
                    names.append(name)
                continue
            if matches:
                key = (caller_id, matches[0])
                record = internal.setdefault(
                    key,
                    {
                        "caller_id": caller_id,
                        "target_id": matches[0],
                        "resolution": resolution,
                        "call_count": 0,
                        "file_path": caller["file_path"],
                    },
                )
            else:
                key = (caller_id, name)
                record = external.setdefault(
                    key,
                    {
                        "caller_id": caller_id,
                        "target_name": name,
                        "call_count": 0,
                        "file_path": caller["file_path"],
                    },
                )
            record["call_count"] += 1

    return list(internal.values()), list(external.values()), ambiguous
