"""Repository-scoped reads that answer questions about a code graph.

Every function takes the repository it reads, so a caller that binds the
repository once (as the agent's tools do) cannot read another one's graph.
"""

from typing import Any

from app.database.driver import get_neo4j_driver
from app.embeddings.constants import FUNCTION_EMBEDDING_INDEX


# Function names are not unique, so name lookups may match several
# definitions; each result row identifies the definition it came from.
CALLERS_QUERY = """
MATCH (caller:Function {repo_name: $repo_name})-[:CALLS]->(target)
WHERE target.repo_name = $repo_name
  AND (target:Function OR target:ExternalFunction)
  AND (target.name = $func_name OR target.qualified_name = $func_name)
RETURN coalesce(caller.qualified_name, caller.name) AS caller,
       collect(DISTINCT caller.file_path) AS file_paths,
       coalesce(target.qualified_name, target.name) AS target,
       target.file_path AS target_file,
       coalesce(target.is_external, false) AS target_is_external
ORDER BY caller, target_file
LIMIT 100
"""

CODEBASE_STRUCTURE_QUERY = """
MATCH (f:File {repo_name: $repo_name})
RETURN f.path AS file_path
ORDER BY f.path
"""

FUNCTIONS_IN_FILE_QUERY = """
MATCH (f:File {path: $file_path, repo_name: $repo_name})-[:DEFINES]->
      (fn:Function)
RETURN coalesce(fn.qualified_name, fn.name) AS function_name,
       fn.start_line AS start_line
ORDER BY start_line, function_name
"""

OUTGOING_DEPENDENCIES_QUERY = """
MATCH (caller:Function {repo_name: $repo_name})-[:CALLS]->(target)
WHERE caller.name = $func_name OR caller.qualified_name = $func_name
RETURN coalesce(caller.qualified_name, caller.name) AS caller_name,
       caller.file_path AS caller_file,
       coalesce(target.qualified_name, target.name) AS target_name,
       target.file_path AS target_file,
       coalesce(target.is_external, false) AS is_external
ORDER BY caller_file, caller_name, target_name, target_file
"""

EXTERNAL_DEPENDENCIES_QUERY = """
MATCH (fn:ExternalFunction {repo_name: $repo_name})
RETURN fn.name AS function_name
ORDER BY fn.name
"""

SEMANTIC_CODE_SEARCH_QUERY = f"""
MATCH (node:Function)
  SEARCH node IN (
    VECTOR INDEX {FUNCTION_EMBEDDING_INDEX}
    FOR $query_vector
    WHERE node.repo_name = $repo_name
    LIMIT $top_k
  ) SCORE AS score
RETURN coalesce(node.qualified_name, node.name) AS function_name,
       node.file_path AS file_path,
       score
ORDER BY score DESC
"""

ARCHITECTURAL_SUBSYSTEMS_QUERY = """
MATCH (c:Community {repo_name: $repo_name})
OPTIONAL MATCH (f:Function {repo_name: $repo_name})-[:IN_COMMUNITY]->(c)
RETURN c.community_id AS id,
       c.name AS module_title,
       c.description AS module_description,
       count(f) AS function_count
ORDER BY function_count DESC
"""

FIND_FUNCTIONS_BY_NAME_QUERY = """
MATCH (fn:Function {repo_name: $repo_name})
WHERE toLower(fn.name) CONTAINS toLower($func_name)
   OR toLower(fn.qualified_name) CONTAINS toLower($func_name)
RETURN coalesce(fn.qualified_name, fn.name) AS function_name,
       fn.file_path AS file_path,
       fn.signature AS signature,
       fn.start_line AS start_line,
       fn.end_line AS end_line
ORDER BY CASE
             WHEN $func_name IN [fn.name, fn.qualified_name] THEN 0
             WHEN toLower($func_name) IN
                  [toLower(fn.name), toLower(fn.qualified_name)] THEN 1
             ELSE 2
         END,
         function_name, file_path, start_line, fn.start_column
LIMIT $limit
"""

# Resolves each request on its own. Source is returned only for a single match,
# so listing the candidates for an ambiguous name never loads their code.
FUNCTION_SOURCES_QUERY = """
UNWIND range(0, size($requests) - 1) AS request_index
WITH request_index, $requests[request_index] AS request
CALL (request) {
    MATCH (fn:Function {repo_name: $repo_name})
    WHERE (fn.name = request.name OR fn.qualified_name = request.name)
      AND (request.file_path IS NULL OR fn.file_path = request.file_path)
      AND (request.start_line IS NULL OR fn.start_line = request.start_line)
    WITH fn
    ORDER BY fn.file_path, fn.start_line, fn.start_column
    LIMIT $limit
    RETURN collect(fn) AS matches
}
UNWIND matches AS fn
RETURN request_index,
       elementId(fn) AS node_id,
       coalesce(fn.qualified_name, fn.name) AS function_name,
       fn.file_path AS file_path,
       fn.signature AS signature,
       fn.start_line AS start_line,
       fn.start_column AS start_column,
       fn.end_line AS end_line,
       fn.end_column AS end_column,
       CASE WHEN size(matches) = 1 THEN fn.raw_code END AS code
ORDER BY request_index, file_path, start_line, start_column
"""

FUNCTION_SIZES_QUERY = """
MATCH (fn:Function {repo_name: $repo_name})
WHERE fn.file_path IN $file_paths
RETURN fn.file_path AS file_path,
       fn.start_line AS start_line,
       fn.start_column AS start_column,
       fn.end_line AS end_line,
       fn.end_column AS end_column,
       size(coalesce(fn.raw_code, '')) AS characters
"""

# Ingestion records the simple names a caller uses that match several
# definitions, instead of linking the call to an arbitrary one.
POSSIBLE_CALLERS_QUERY = """
MATCH (caller:Function {repo_name: $repo_name})
WHERE $simple_name IN caller.ambiguous_calls
RETURN coalesce(caller.qualified_name, caller.name) AS caller,
       caller.file_path AS file_path,
       caller.start_line AS start_line
ORDER BY file_path, start_line, caller
LIMIT $limit
"""


async def _read_records(query: str, **parameters: Any) -> list[dict[str, Any]]:
    """Run one read query in a fresh session and return its records."""

    async with get_neo4j_driver().session() as session:
        result = await session.run(query, **parameters)
        return await result.data()


async def fetch_callers(repo_name: str, function_name: str) -> list[dict[str, Any]]:
    """Return the direct callers of every definition with this name."""

    return await _read_records(
        CALLERS_QUERY,
        repo_name=repo_name,
        func_name=function_name,
    )


async def fetch_file_paths(repo_name: str) -> list[dict[str, Any]]:
    """Return every stored source file path, sorted."""

    return await _read_records(CODEBASE_STRUCTURE_QUERY, repo_name=repo_name)


async def fetch_functions_in_file(
    repo_name: str,
    file_path: str,
) -> list[dict[str, Any]]:
    """Return the functions one file defines, in source order."""

    return await _read_records(
        FUNCTIONS_IN_FILE_QUERY,
        repo_name=repo_name,
        file_path=file_path,
    )


async def fetch_outgoing_dependencies(
    repo_name: str,
    function_name: str,
) -> list[dict[str, Any]]:
    """Return what every definition with this name calls."""

    return await _read_records(
        OUTGOING_DEPENDENCIES_QUERY,
        repo_name=repo_name,
        func_name=function_name,
    )


async def fetch_external_functions(repo_name: str) -> list[dict[str, Any]]:
    """Return the called functions that are not defined in the repository."""

    return await _read_records(EXTERNAL_DEPENDENCIES_QUERY, repo_name=repo_name)


async def search_functions_by_embedding(
    repo_name: str,
    query_vector: list[float],
    top_k: int,
) -> list[dict[str, Any]]:
    """Return the functions nearest to ``query_vector``, best match first."""

    return await _read_records(
        SEMANTIC_CODE_SEARCH_QUERY,
        repo_name=repo_name,
        query_vector=query_vector,
        top_k=top_k,
    )


async def fetch_architectural_subsystems(repo_name: str) -> list[dict[str, Any]]:
    """Return the labeled communities, largest first."""

    return await _read_records(ARCHITECTURAL_SUBSYSTEMS_QUERY, repo_name=repo_name)


async def find_functions_by_name(
    repo_name: str,
    function_name: str,
    limit: int,
) -> list[dict[str, Any]]:
    """Return functions whose name contains the text, exact matches first."""

    return await _read_records(
        FIND_FUNCTIONS_BY_NAME_QUERY,
        repo_name=repo_name,
        func_name=function_name,
        limit=limit,
    )


async def fetch_function_sources(
    repo_name: str,
    requests: list[dict[str, Any]],
    limit: int,
) -> list[dict[str, Any]]:
    """Return the definitions matching each request's name, file and start line.

    Rows carry the ``request_index`` they answer, and ``code`` only when that
    request matches a single definition.
    """

    return await _read_records(
        FUNCTION_SOURCES_QUERY,
        repo_name=repo_name,
        requests=requests,
        limit=limit,
    )


async def fetch_function_sizes(
    repo_name: str,
    file_paths: list[str],
) -> list[dict[str, Any]]:
    """Return the span and code size of every function in these files."""

    return await _read_records(
        FUNCTION_SIZES_QUERY,
        repo_name=repo_name,
        file_paths=file_paths,
    )


async def fetch_possible_callers(
    repo_name: str,
    simple_name: str,
    limit: int,
) -> list[dict[str, Any]]:
    """Return functions that call this name without one resolved definition."""

    return await _read_records(
        POSSIBLE_CALLERS_QUERY,
        repo_name=repo_name,
        simple_name=simple_name,
        limit=limit,
    )
