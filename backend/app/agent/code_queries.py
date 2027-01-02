"""Repository-scoped reads that answer questions about a code graph.

Every function takes the repository it reads, so a caller that binds the
repository once (as the agent's tools do) cannot read another one's graph.
"""

from typing import Any

from app.database.driver import get_neo4j_driver
from app.embeddings.constants import FUNCTION_EMBEDDING_INDEX, LOCAL_FUNCTION_EMBEDDING_INDEX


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


# Hybrid search. ``$path`` limits a query to one file or directory, and
# ``$test_paths`` is a pattern of test files, which come last wherever a limit
# could cut something off. Definitions carry their size but not their code.
_IN_PATH = (
    "($path IS NULL OR {0} = $path OR {0} STARTS WITH $path + '/'"
    " OR {0} ENDS WITH '/' + $path)"
)

# Generated code can hold a whole file on one line.
MAX_LINE_LENGTH = 1_000

# Python stores each @overload signature as a function whose body is ``...``.
_LOCATED_DEFINITION = """
       elementId(definition) AS node_id,
       coalesce(definition.kind, 'function') AS kind,
       coalesce(definition.qualified_name, definition.name) AS name,
       definition.file_path AS file_path,
       definition.start_line AS start_line,
       definition.start_column AS start_column,
       definition.end_line AS end_line,
       definition.end_column AS end_column,
       size(coalesce(definition.raw_code, '')) AS characters,
       right(coalesce(definition.raw_code, ''), 100) =~ '(?s).*:\\\\s*\\\\.\\\\.\\\\.\\\\s*'
           AS is_stub
"""

NAMED_DEFINITIONS_QUERY = f"""
UNWIND $names AS wanted
CALL (wanted) {{
    MATCH (definition:Function|Variable {{repo_name: $repo_name, name: wanted.name}})
    WHERE {_IN_PATH.format('definition.file_path')}
    RETURN definition
    ORDER BY CASE
                 WHEN definition.qualified_name = wanted.qualified_name THEN 0
                 WHEN definition.qualified_name ENDS WITH wanted.member THEN 1
                 ELSE 2
             END,
             definition.file_path =~ $test_paths,
             definition.file_path, definition.start_line, definition.start_column
    LIMIT $limit
}}
RETURN wanted.name AS wanted, {_LOCATED_DEFINITION}
"""

# Tests the text of every file inside the database, but splits only the files
# that are returned into lines. One extra file shows whether there are more.
LITERAL_LINES_QUERY = f"""
UNWIND $terms AS term
CALL (term) {{
    MATCH (file:File {{repo_name: $repo_name}})
    WHERE file.source_text IS NOT NULL
      AND {_IN_PATH.format('file.path')}
      AND CASE WHEN term.ignore_case THEN toLower(file.source_text) CONTAINS term.text
               ELSE file.source_text CONTAINS term.text END
      AND file.source_text =~ term.pattern
    WITH file,
         file.path =~ $test_paths AS is_test,
         size(split(CASE WHEN term.ignore_case THEN toLower(file.source_text)
                         ELSE file.source_text END, term.text)) AS uses
    ORDER BY is_test, uses DESC, file.path
    LIMIT $file_limit + 1
    WITH file, is_test, uses, split(file.source_text, '\\n') AS lines
    WITH file, is_test, uses, lines,
         [line IN range(0, size(lines) - 1) WHERE lines[line] =~ term.pattern] AS hits
    // Later uses matter as much as earlier ones, which are often documentation.
    WITH file, is_test, uses, lines,
         CASE WHEN size(hits) <= $line_limit THEN hits
              ELSE hits[..$line_limit / 2] + hits[-($line_limit / 2)..] END AS hits
    RETURN file.path AS file_path, is_test, uses,
           [line IN hits | {{line: line + 1, text: left(trim(lines[line]), 120)}}] AS hits
}}
RETURN term.index AS term_index, file_path, hits
ORDER BY term_index, is_test, uses DESC, file_path
"""

DEFINITIONS_AROUND_LINES_QUERY = f"""
UNWIND $files AS file
MATCH (definition:Function|Variable {{repo_name: $repo_name, file_path: file.path}})
WHERE any(line IN file.lines
          WHERE definition.start_line <= line AND line <= definition.end_line)
RETURN {_LOCATED_DEFINITION}
"""

SIMILAR_FUNCTIONS_QUERY = f"""
MATCH (definition:Function)
  SEARCH definition IN (
    VECTOR INDEX {FUNCTION_EMBEDDING_INDEX}
    FOR $query_vector
    WHERE definition.repo_name = $repo_name
    LIMIT $top_k
  ) SCORE AS score
WITH definition, score
WHERE {_IN_PATH.format('definition.file_path')}
RETURN score, {_LOCATED_DEFINITION}
ORDER BY score DESC
"""

LOCAL_EMBEDDING_VERSION_QUERY = """
MATCH (repository:Repository {repo_name: $repo_name})
RETURN repository.local_embedding_version AS version
"""

# The repository names a version only while all of its functions have it.
LOCALLY_SIMILAR_FUNCTIONS_QUERY = f"""
MATCH (:Repository {{repo_name: $repo_name, local_embedding_version: $version}})
MATCH (definition:Function)
  SEARCH definition IN (
    VECTOR INDEX {LOCAL_FUNCTION_EMBEDDING_INDEX}
    FOR $query_vector
    WHERE definition.repo_name = $repo_name
      AND definition.local_embedding_version = $version
    LIMIT $top_k
  ) SCORE AS score
WITH definition, score
WHERE {_IN_PATH.format('definition.file_path')}
RETURN score, {_LOCATED_DEFINITION}
ORDER BY score DESC
"""

# Says where each function contains the words, which are given in lower case.
WORD_MATCHES_QUERY = f"""
MATCH (definition:Function {{repo_name: $repo_name}})
WHERE {_IN_PATH.format('definition.file_path')}
  AND ($excluded_paths IS NULL OR NOT definition.file_path =~ $excluded_paths)
WITH definition,
     toLower(coalesce(definition.qualified_name, definition.name)) AS name,
     toLower(definition.file_path) AS path,
     toLower(coalesce(definition.raw_code, '')) AS code
WITH definition,
     [word IN $words WHERE name CONTAINS word] AS in_name,
     [word IN $words WHERE path CONTAINS word] AS in_path,
     [word IN $words WHERE code CONTAINS word] AS in_code
WHERE size(in_name) + size(in_path) + size(in_code) > 0
RETURN elementId(definition) AS node_id, in_name, in_path, in_code
ORDER BY definition.file_path, definition.start_line, definition.start_column
"""

LOCATED_FUNCTIONS_QUERY = f"""
MATCH (definition:Function)
WHERE elementId(definition) IN $node_ids AND definition.repo_name = $repo_name
RETURN {_LOCATED_DEFINITION}
"""

# A class is stored only in the symbols of its file. This text can match
# something else, so the decoded symbols have the last word.
CLASS_FILES_QUERY = f"""
UNWIND $names AS name
CALL (name) {{
    MATCH (file:File {{repo_name: $repo_name}})
    WHERE file.symbols CONTAINS ',"' + name + '",['
      AND {_IN_PATH.format('file.path')}
    RETURN file
    ORDER BY file.path =~ $test_paths, file.path
    LIMIT $limit
}}
RETURN name AS wanted, file.path AS file_path, file.symbols AS symbols
"""

SYMBOLS_OF_FILES_QUERY = """
MATCH (file:File {repo_name: $repo_name})
WHERE file.path IN $file_paths
RETURN file.path AS file_path, file.symbols AS symbols
"""

LIMITED_FILE_PATHS_QUERY = """
MATCH (file:File {repo_name: $repo_name})
RETURN file.path AS file_path
LIMIT $limit
"""

MEMBERS_QUERY = f"""
UNWIND $members AS member
MATCH (definition:Function|Variable {{
    repo_name: $repo_name, file_path: member.file_path, name: member.name
}})
WHERE definition.qualified_name = member.qualified_name
RETURN member.index AS member_index, {_LOCATED_DEFINITION}
"""

# The last matching line before ``before_line`` declares the class around it.
CLASS_HEADERS_QUERY = """
UNWIND $classes AS class
MATCH (file:File {repo_name: $repo_name, path: class.file_path})
WHERE file.source_text IS NOT NULL
WITH class, file, split(file.source_text, '\\n') AS lines
WITH class, file, lines,
     [line IN range(0, coalesce(class.before_line, size(lines) + 1) - 2)
      WHERE lines[line] =~ class.pattern][-1] AS header
WHERE header IS NOT NULL
RETURN class.index AS class_index,
       elementId(file) AS file_id,
       size(lines) - CASE WHEN lines[-1] = '' THEN 1 ELSE 0 END AS file_lines,
       header + 1 AS start_line,
       [line IN lines[header..header + $line_limit]
        | CASE WHEN size(line) <= $max_line_length THEN line END] AS lines
"""

SOURCE_LINES_QUERY = """
UNWIND $ranges AS wanted
MATCH (file:File {repo_name: $repo_name, path: wanted.file_path})
WHERE file.source_text IS NOT NULL
WITH wanted, file, split(file.source_text, '\\n') AS lines
RETURN wanted.index AS range_index,
       elementId(file) AS file_id,
       size(lines) - CASE WHEN lines[-1] = '' THEN 1 ELSE 0 END AS file_lines,
       [line IN lines[wanted.start_line - 1..wanted.end_line]
        | CASE WHEN size(line) <= $max_line_length THEN line END] AS lines
"""

DEFINITION_CODE_QUERY = """
MATCH (definition:Function|Variable)
WHERE elementId(definition) IN $node_ids
  AND definition.repo_name = $repo_name
  AND size(definition.raw_code) <= $max_characters
RETURN elementId(definition) AS node_id, definition.raw_code AS code
"""

SHORT_VALUES_QUERY = f"""
MATCH (definition:Variable {{repo_name: $repo_name}})
WHERE definition.name IN $names
  AND (definition.name IN $shared_names OR definition.file_path IN $file_paths)
  AND size(definition.raw_code) <= $max_characters
  AND NOT definition.file_path =~ $test_paths
RETURN definition.raw_code AS code, {_LOCATED_DEFINITION}
ORDER BY file_path, start_line, start_column, name
LIMIT $limit
"""

# Finds defaults kept as entries of a stored mapping, such as "TIMEOUT": 5.
MAPPING_ENTRIES_QUERY = """
MATCH (file:File {repo_name: $repo_name})
      -[:DECLARES]->(definition:Variable {repo_name: $repo_name})
WHERE NOT file.path =~ $test_paths
  AND any(key IN $keys WHERE definition.raw_code CONTAINS key)
WITH file, definition, split(definition.raw_code, '\\n') AS lines
UNWIND range(1, size(lines) - 1) AS line
WITH file, definition, line, lines[line] AS text
WHERE text =~ $pattern
RETURN elementId(file) AS file_id,
       file.path AS file_path,
       definition.qualified_name AS name,
       definition.start_line + line AS line,
       text
ORDER BY file_path, line
LIMIT $limit
"""

CALLS_BETWEEN_QUERY = """
MATCH (caller:Function)-[:CALLS]->(target:Function)
WHERE elementId(caller) IN $node_ids
  AND elementId(target) IN $node_ids
  AND caller.repo_name = $repo_name
  AND target.repo_name = $repo_name
RETURN elementId(caller) AS caller_id, elementId(target) AS target_id
"""

CALLED_FUNCTIONS_QUERY = """
MATCH (caller:Function)
WHERE elementId(caller) IN $node_ids AND caller.repo_name = $repo_name
CALL (caller) {
    MATCH (caller)-[call:CALLS]->(target:Function {repo_name: $repo_name})
    RETURN target, call.call_count AS call_count
    ORDER BY call_count DESC, target.file_path, target.start_line
    LIMIT $limit
}
RETURN elementId(caller) AS caller_id,
       elementId(target) AS node_id,
       coalesce(target.qualified_name, target.name) AS name,
       target.file_path AS file_path,
       target.start_line AS start_line,
       target.end_line AS end_line
"""


async def fetch_named_definitions(
    repo_name: str, names: list[dict[str, str]], path: str | None, test_paths: str, limit: int
) -> list[dict[str, Any]]:
    """Return up to ``limit`` definitions of each simple name, best match first.

    Each entry holds the ``name``, the ``qualified_name`` that was asked for and
    ``member``, the end of a qualified name that also satisfies it.
    """

    return await _read_records(
        NAMED_DEFINITIONS_QUERY,
        repo_name=repo_name, names=names, path=path, test_paths=test_paths, limit=limit,
    )


async def fetch_literal_lines(
    repo_name: str,
    terms: list[dict[str, Any]],
    path: str | None,
    test_paths: str,
    file_limit: int,
    line_limit: int,
) -> list[dict[str, Any]]:
    """Return lines matching each term, in one file more than ``file_limit``.

    A term's ``text`` selects files quickly, and its ``pattern`` must match the
    whole line. Of many matches in one file the first and the last are returned.
    """

    return await _read_records(
        LITERAL_LINES_QUERY,
        repo_name=repo_name, terms=terms, path=path, test_paths=test_paths,
        file_limit=file_limit, line_limit=line_limit,
    )


async def fetch_definitions_around(
    repo_name: str, files: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Return every definition that covers one of the ``lines`` of its file."""

    return await _read_records(
        DEFINITIONS_AROUND_LINES_QUERY, repo_name=repo_name, files=files
    )


async def fetch_similar_functions(
    repo_name: str, query_vector: list[float], path: str | None, top_k: int
) -> list[dict[str, Any]]:
    """Return those of the ``top_k`` nearest functions that are in ``path``."""

    return await _read_records(
        SIMILAR_FUNCTIONS_QUERY,
        repo_name=repo_name, query_vector=query_vector, path=path, top_k=top_k,
    )


async def fetch_local_embedding_version(repo_name: str) -> str | None:
    """Return the version of the repository's local embeddings, if they are complete."""

    rows = await _read_records(LOCAL_EMBEDDING_VERSION_QUERY, repo_name=repo_name)
    return rows[0]["version"] if rows else None


async def fetch_locally_similar_functions(
    repo_name: str, query_vector: list[float], version: str, path: str | None, top_k: int
) -> list[dict[str, Any]]:
    """Return those of the ``top_k`` nearest functions that are in ``path``.

    Compares only local embeddings of ``version``.
    """

    return await _read_records(
        LOCALLY_SIMILAR_FUNCTIONS_QUERY,
        repo_name=repo_name, query_vector=query_vector, version=version, path=path, top_k=top_k,
    )


async def fetch_word_matches(
    repo_name: str, words: list[str], path: str | None, excluded_paths: str | None
) -> list[dict[str, Any]]:
    """Return every function whose name, path or code contains one of ``words``."""

    return await _read_records(
        WORD_MATCHES_QUERY,
        repo_name=repo_name, words=words, path=path, excluded_paths=excluded_paths,
    )


async def fetch_located_functions(
    repo_name: str, node_ids: list[str]
) -> list[dict[str, Any]]:
    """Return the location of each of these functions, in no particular order."""

    return await _read_records(
        LOCATED_FUNCTIONS_QUERY, repo_name=repo_name, node_ids=node_ids
    )


async def fetch_class_files(
    repo_name: str, names: list[str], path: str | None, test_paths: str, limit: int
) -> list[dict[str, Any]]:
    """Return the symbols of up to ``limit`` files that may define each class."""

    return await _read_records(
        CLASS_FILES_QUERY,
        repo_name=repo_name, names=names, path=path, test_paths=test_paths, limit=limit,
    )


async def fetch_symbols_of_files(
    repo_name: str, file_paths: list[str]
) -> list[dict[str, Any]]:
    """Return the stored symbols of these files."""

    return await _read_records(
        SYMBOLS_OF_FILES_QUERY, repo_name=repo_name, file_paths=file_paths
    )


async def fetch_limited_file_paths(repo_name: str, limit: int) -> list[str]:
    """Return at most ``limit`` stored file paths, in no particular order."""

    records = await _read_records(
        LIMITED_FILE_PATHS_QUERY, repo_name=repo_name, limit=limit
    )
    return [record["file_path"] for record in records]


async def fetch_members(
    repo_name: str, members: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Return the definitions with exactly these files and qualified names."""

    return await _read_records(MEMBERS_QUERY, repo_name=repo_name, members=members)


async def fetch_class_headers(
    repo_name: str, classes: list[dict[str, Any]], line_limit: int
) -> list[dict[str, Any]]:
    """Return up to ``line_limit`` lines from where each class is declared.

    A line longer than ``MAX_LINE_LENGTH`` is returned as ``None``.
    """

    return await _read_records(
        CLASS_HEADERS_QUERY,
        repo_name=repo_name, classes=classes, line_limit=line_limit,
        max_line_length=MAX_LINE_LENGTH,
    )


async def fetch_source_lines(
    repo_name: str, ranges: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Return the exact lines of these file ranges; 1-based and inclusive.

    A line longer than ``MAX_LINE_LENGTH`` is returned as ``None``.
    """

    return await _read_records(
        SOURCE_LINES_QUERY,
        repo_name=repo_name, ranges=ranges, max_line_length=MAX_LINE_LENGTH,
    )


async def fetch_definition_code(
    repo_name: str, node_ids: list[str], max_characters: int
) -> dict[str, str]:
    """Return the code of these definitions, leaving out any that is larger."""

    records = await _read_records(
        DEFINITION_CODE_QUERY,
        repo_name=repo_name, node_ids=node_ids, max_characters=max_characters,
    )
    return {record["node_id"]: record["code"] for record in records}


async def fetch_short_values(
    repo_name: str,
    names: list[str],
    shared_names: list[str],
    file_paths: list[str],
    test_paths: str,
    max_characters: int,
    limit: int,
) -> list[dict[str, Any]]:
    """Return short variables by name, with their code.

    ``shared_names`` match in the whole repository, other names in ``file_paths``.
    """

    return await _read_records(
        SHORT_VALUES_QUERY,
        repo_name=repo_name, names=names, shared_names=shared_names,
        file_paths=file_paths, test_paths=test_paths,
        max_characters=max_characters, limit=limit,
    )


async def fetch_mapping_entries(
    repo_name: str, keys: list[str], pattern: str, test_paths: str, limit: int
) -> list[dict[str, Any]]:
    """Return the lines of stored mappings that match ``pattern``.

    ``keys`` are the texts one of which such a mapping contains.
    """

    return await _read_records(
        MAPPING_ENTRIES_QUERY,
        repo_name=repo_name, keys=keys, pattern=pattern, test_paths=test_paths, limit=limit,
    )


async def fetch_calls_between(
    repo_name: str, node_ids: list[str]
) -> list[dict[str, Any]]:
    """Return the resolved calls from one of these functions to another."""

    return await _read_records(
        CALLS_BETWEEN_QUERY, repo_name=repo_name, node_ids=node_ids
    )


async def fetch_called_functions(
    repo_name: str, node_ids: list[str], limit: int
) -> list[dict[str, Any]]:
    """Return where up to ``limit`` functions called by each of these are."""

    return await _read_records(
        CALLED_FUNCTIONS_QUERY, repo_name=repo_name, node_ids=node_ids, limit=limit
    )


CALL_PATH_ROOTS_QUERY = """
MATCH (fn:Function {repo_name: $repo_name})
WHERE (fn.name = $name OR fn.qualified_name = $name)
  AND NOT (fn:ExternalFunction OR coalesce(fn.is_external, fn.external, false))
  AND ($include_tests OR NOT coalesce(fn.file_path, '') =~ $test_paths)
  AND ($path IS NULL OR fn.file_path = $path)
  AND ($start_line IS NULL OR fn.start_line = $start_line)
  AND ($start_column IS NULL OR coalesce(fn.start_column, 0) + 1 = $start_column)
RETURN coalesce(fn.entity_id, elementId(fn)) AS id, coalesce(fn.qualified_name, fn.name) AS name,
       fn.file_path AS path, fn.start_line AS line, fn.start_column AS column
ORDER BY path, line, column, name, id
LIMIT $limit
"""

# Use persistent definition IDs between batches. Older graphs can still supply
# local evidence via element IDs for nodes that predate definition identities.
CALL_PATH_FRONTIER_QUERY = """
CALL () {
    MATCH (caller:Function {repo_name: $repo_name})
    WHERE caller.entity_id IN $caller_ids
    RETURN caller
    UNION ALL
    MATCH (caller:Function {repo_name: $repo_name})
    WHERE elementId(caller) IN $caller_ids AND caller.entity_id IS NULL
    RETURN caller
}
RETURN coalesce(caller.entity_id, elementId(caller)) AS id,
       coalesce(caller.ambiguous_calls, [])[..$ambiguity_limit] AS ambiguous,
       COLLECT {
           MATCH (caller)-[call:CALLS]->(target {repo_name: $repo_name})
           WHERE (target:Function OR target:ExternalFunction)
             AND ($include_tests OR NOT coalesce(target.file_path, '') =~ $test_paths)
           WITH target, call,
                target:ExternalFunction OR coalesce(target.is_external, target.external, false)
                    AS external,
                coalesce(call.inferred_from_file_scope, false) AS inferred
           ORDER BY external, inferred, target.file_path, target.start_line, target.start_column,
                    target.name, elementId(target)
           LIMIT $call_limit
           RETURN {
               id: coalesce(target.entity_id, elementId(target)),
               name: coalesce(target.qualified_name, target.name),
               path: target.file_path, line: target.start_line, column: target.start_column,
               external: external, inferred: inferred,
               resolution: call.resolution, count: call.call_count
           } AS step
       } AS calls
"""


async def fetch_call_path_roots(
    repo_name: str,
    name: str,
    *,
    path: str | None,
    start_line: int | None,
    start_column: int | None,
    include_tests: bool,
    test_paths: str,
    limit: int,
) -> list[dict[str, Any]]:
    """Find exact in-scope definitions before choosing a root."""

    return await _read_records(
        CALL_PATH_ROOTS_QUERY, repo_name=repo_name, name=name, path=path,
        start_line=start_line, start_column=start_column, include_tests=include_tests,
        test_paths=test_paths, limit=limit,
    )


async def fetch_call_path_frontier(
    repo_name: str,
    caller_ids: list[str],
    *,
    include_tests: bool,
    test_paths: str,
    ambiguity_limit: int,
    call_limit: int,
) -> list[dict[str, Any]]:
    """Fetch bounded outgoing evidence for a batch of already resolved definitions."""

    return await _read_records(
        CALL_PATH_FRONTIER_QUERY, repo_name=repo_name, caller_ids=caller_ids,
        include_tests=include_tests, test_paths=test_paths,
        ambiguity_limit=ambiguity_limit, call_limit=call_limit,
    )
