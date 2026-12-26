"""Repository-scoped reads that answer questions about a code graph.

Every function takes the repository it reads, so a caller that binds the
repository once (as the agent's tools do) cannot read another one's graph.
"""

from typing import Any

from app.database.driver import get_neo4j_driver
from app.embeddings.constants import FUNCTION_EMBEDDING_INDEX


# A definition is a Function, or a Variable with its ``kind``. Repositories
# ingested before variables were stored have only functions.

# Function names are not unique, so name lookups may match several
# definitions; each result row identifies the definition it came from.
# UNION keeps a function that matches by both names from counting twice.
CALLERS_QUERY = """
CALL () {
  MATCH (target:Function {repo_name: $repo_name, name: $func_name}) RETURN target
  UNION
  MATCH (target:Function {repo_name: $repo_name, qualified_name: $func_name}) RETURN target
  UNION
  MATCH (target:ExternalFunction {repo_name: $repo_name, name: $func_name})
  WHERE NOT EXISTS { MATCH (:Function {repo_name: $repo_name, name: $func_name}) }
  RETURN target
}
MATCH (caller:Function {repo_name: $repo_name})-[:CALLS]->(target)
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

DEFINITIONS_IN_FILE_QUERY = """
MATCH (file:File {path: $file_path, repo_name: $repo_name})
UNWIND ['function', 'constant', 'class attribute'] AS kind
CALL (file, kind) {
    MATCH (file)-[:DEFINES|DECLARES]->(definition {repo_name: $repo_name})
    WHERE coalesce(definition.kind, 'function') = kind
    RETURN coalesce(definition.qualified_name, definition.name) AS name,
           definition.start_line AS start_line,
           definition.start_column AS start_column
    ORDER BY start_line, start_column, name
    LIMIT $limit
}
RETURN kind, name, start_line
ORDER BY start_line, start_column, name
"""

OUTGOING_DEPENDENCIES_QUERY = """
MATCH (caller:Function {repo_name: $repo_name})-[:CALLS]->(target)
WHERE target.repo_name = $repo_name
  AND (caller.name = $func_name OR caller.qualified_name = $func_name)
RETURN coalesce(caller.qualified_name, caller.name) AS caller_name,
       caller.file_path AS caller_file,
       caller.start_line AS caller_line,
       caller.start_column AS caller_column,
       coalesce(target.qualified_name, target.name) AS target_name,
       target.file_path AS target_file,
       coalesce(target.is_external, false) AS is_external
ORDER BY caller_file, caller_name, caller_line, caller_column, target_name, target_file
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
RETURN c.community_id AS id,
       c.name AS module_title,
       c.description AS module_description,
       COUNT { (c)<-[:IN_COMMUNITY]-() } AS function_count
ORDER BY function_count DESC
"""

# Each kind has its own limit, so the methods of a class cannot crowd out its
# attributes.
FIND_DEFINITIONS_BY_NAME_QUERY = """
CALL () {
    MATCH (fn:Function {repo_name: $repo_name})
    WHERE toLower(fn.name) CONTAINS toLower($name)
       OR toLower(fn.qualified_name) CONTAINS toLower($name)
    RETURN collect(fn) AS matches
    UNION ALL
    MATCH (variable:Variable {repo_name: $repo_name})
    WHERE toLower(variable.name) CONTAINS toLower($name)
       OR toLower(variable.qualified_name) CONTAINS toLower($name)
    RETURN collect(variable) AS matches
}
CALL (matches) {
    UNWIND matches AS definition
    RETURN definition
    ORDER BY CASE
                 WHEN $name IN [definition.name, definition.qualified_name]
                 THEN 0
                 WHEN toLower($name) IN
                      [toLower(definition.name), toLower(definition.qualified_name)]
                 THEN 1
                 ELSE 2
             END,
             coalesce(definition.qualified_name, definition.name),
             definition.file_path, definition.start_line, definition.start_column
    LIMIT $limit
}
RETURN coalesce(definition.kind, 'function') AS kind,
       coalesce(definition.qualified_name, definition.name) AS name,
       definition.file_path AS file_path,
       definition.signature AS signature,
       definition.start_line AS start_line,
       definition.end_line AS end_line
"""

# Resolves each request on its own. Source is returned only for a single match,
# so listing the candidates for an ambiguous name never loads their code.
DEFINITION_SOURCES_QUERY = """
UNWIND range(0, size($requests) - 1) AS request_index
WITH request_index, $requests[request_index] AS request
CALL (request) {
    MATCH (definition:Function|Variable {repo_name: $repo_name})
    WHERE (definition.name = request.name
           OR definition.qualified_name = request.name)
      AND (request.file_path IS NULL OR definition.file_path = request.file_path)
      AND (request.start_line IS NULL OR definition.start_line = request.start_line)
    WITH definition
    ORDER BY definition.file_path, definition.start_line, definition.start_column
    LIMIT $limit
    RETURN collect(definition) AS matches
}
UNWIND matches AS definition
RETURN request_index,
       elementId(definition) AS node_id,
       coalesce(definition.kind, 'function') AS kind,
       coalesce(definition.qualified_name, definition.name) AS name,
       definition.file_path AS file_path,
       definition.signature AS signature,
       definition.start_line AS start_line,
       definition.start_column AS start_column,
       definition.end_line AS end_line,
       definition.end_column AS end_column,
       CASE WHEN size(matches) = 1 THEN definition.raw_code END AS code
ORDER BY request_index, file_path, start_line, start_column
"""

DEFINITION_SIZES_QUERY = """
MATCH (definition:Function|Variable {repo_name: $repo_name})
WHERE definition.file_path IN $file_paths
RETURN definition.file_path AS file_path,
       definition.start_line AS start_line,
       definition.start_column AS start_column,
       definition.end_line AS end_line,
       definition.end_column AS end_column,
       size(coalesce(definition.raw_code, '')) AS characters
"""

# Ingestion links a call to a definition only when the source proves which one is
# meant. It records a call that reaches several definitions on the caller, and
# treats a call without evidence as external, even if the repository defines a
# function of that name.
POSSIBLE_CALLERS_QUERY = """
CALL () {
    MATCH (caller:Function {repo_name: $repo_name})
    WHERE $simple_name IN caller.ambiguous_calls
    RETURN caller
    UNION
    MATCH (caller:Function {repo_name: $repo_name})-[:CALLS]->
          (:ExternalFunction {repo_name: $repo_name, name: $simple_name})
    WHERE EXISTS {
        MATCH (:Function {repo_name: $repo_name, name: $simple_name})
    }
    RETURN caller
}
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
    """Return the direct callers of every definition with this name.

    Callers of an external function are left out when the repository defines a
    function of that name: they are only possible callers.
    """

    return await _read_records(
        CALLERS_QUERY,
        repo_name=repo_name,
        func_name=function_name,
    )


async def fetch_file_paths(repo_name: str) -> list[dict[str, Any]]:
    """Return every stored source file path, sorted."""

    return await _read_records(CODEBASE_STRUCTURE_QUERY, repo_name=repo_name)


async def fetch_definitions_in_file(
    repo_name: str,
    file_path: str,
    limit: int,
) -> list[dict[str, Any]]:
    """Return up to ``limit`` definitions per kind in source order."""

    return await _read_records(
        DEFINITIONS_IN_FILE_QUERY,
        repo_name=repo_name,
        file_path=file_path,
        limit=limit,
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


async def find_definitions_by_name(
    repo_name: str,
    name: str,
    limit: int,
) -> list[dict[str, Any]]:
    """Return up to ``limit`` functions, then as many variables, by partial name."""

    return await _read_records(
        FIND_DEFINITIONS_BY_NAME_QUERY,
        repo_name=repo_name,
        name=name,
        limit=limit,
    )


async def fetch_definition_sources(
    repo_name: str,
    requests: list[dict[str, Any]],
    limit: int,
) -> list[dict[str, Any]]:
    """Return the definitions matching each request's name, file and start line.

    Rows carry the ``request_index`` they answer, and ``code`` only when that
    request matches a single definition.
    """

    return await _read_records(
        DEFINITION_SOURCES_QUERY,
        repo_name=repo_name,
        requests=requests,
        limit=limit,
    )


async def fetch_definition_sizes(
    repo_name: str,
    file_paths: list[str],
) -> list[dict[str, Any]]:
    """Return the span and code size of every definition in these files."""

    return await _read_records(
        DEFINITION_SIZES_QUERY,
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
