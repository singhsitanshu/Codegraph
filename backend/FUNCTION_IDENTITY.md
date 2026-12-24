# Function identity parser contract (CG-002)

This is the parser contract for function identity. Since CG-002B the Neo4j writer persists these IDs and merges `Function` nodes by `entity_id`; see [Graph persistence (CG-002B)](#graph-persistence-cg-002b).

## Parsed output

`CodeParser.parse_file(path, source)` returns a frozen `ParsedSource` (`app/parsing/parse_results.py`) with the file's `file_path` (as given, possibly a temporary absolute path), `language`, `defined_classes`, `functions`, `declarations`, `unattributed_calls`, and the file-wide `outgoing_calls`. It has no repository identity yet.

- `functions` holds `ParsedFunction` records: executable definitions with a body. Each has `name`, `qualified_name`, `signature`, `definition_discriminator`, source span, `raw_code`, and the `calls` attributed to its body.
- `declarations` holds `FunctionDeclaration` records with the same metadata but no body and no calls. These are declaration-only TypeScript overload and interface method signatures; their `raw_code` is the declaration.
- Each call is a `CallSite` with `name`, `syntax`, and its source span. The parser records the callee name only; it does not resolve the target.

`identify_parsed_source(parsed, repository=..., file_path=<relative path>)` places a parsed file in a repository and returns an `IdentifiedFile`. This is the only input the graph writer accepts. Its `file_path` is normalized and repository-relative, and absolute or escaping paths raise `ValueError`. Each of its `functions` is an `IdentifiedFunction`, a `ParsedFunction` plus its `entity_id`:

```python
IdentifiedFile(
    repository="example/backend",
    file_path="src/payments.py",
    language="python",
    functions=(
        IdentifiedFunction(
            name="validate",
            qualified_name="PaymentService.validate",
            signature="(self, value)",
            definition_discriminator="signature:(self, value);occurrence:1",
            start_line=42,
            end_line=58,
            start_column=4,
            end_column=21,
            raw_code="def validate(self, value): ...",
            calls=(
                CallSite(name="check", syntax="self.check", start_line=45,
                         end_line=45, start_column=8, end_column=25),
            ),
            entity_id="fn:v1:<64 lowercase SHA-256 hex characters>",
        ),
    ),
)
```

Lines are one-based and inclusive; columns are zero-based Tree-sitter byte columns. `signature` is the whitespace-normalized parameter syntax when exposed by the grammar. Only executable definitions get an `entity_id` and reach Neo4j; declarations are still counted when assigning occurrence discriminators. `unattributed_calls` holds call sites outside a captured function body, or inside an anonymous boundary that cannot be assigned confidently. `outgoing_calls` is a file-wide list of simple call names.

Full GitHub ingest identifies files after converting their temporary paths to repository-relative ones. The webhook pipeline identifies them by their repository-relative event path. `ingest_local_repo.py` identifies them after relativizing their absolute paths.

## Canonical key

`generate_function_entity_id` in `app/parsing/entity_identity.py` computes `fn:v1:` plus SHA-256 over a compact UTF-8 JSON array of:

1. Trimmed repository string, preserving case.
2. Repository-relative POSIX file path; backslashes and dot segments are normalized, and absolute/escaping paths are rejected.
3. Lowercase language key (`python`, `javascript`, `typescript`, `tsx`, `go`, `java`).
4. Lexically qualified name, preserving case.
5. Definition discriminator: `signature:<normalized parameters>;occurrence:<source-order count among the same qualified name and signature>`. When the grammar has no parameter node, the signature part is `unknown` and occurrence supplies the fallback.

The key does not use source code body text, Python `hash()`, Neo4j `elementId`, or React Flow IDs. Unchanged source and canonical path produce the same ID on repeated parses. A path, scope, signature, or occurrence-order change can change an ID. A body-only edit leaves the ID unchanged. Reordering identical signatures can change which physical definition owns occurrence 1 or 2; there is no stable semantic distinction in the current syntax data for those repetitions.

## Language rules

| Language | Captured definitions and qualified name | Discriminator |
| --- | --- | --- |
| Python | Existing `function_definition`, including top-level, class methods, and nested functions. Names are joined from enclosing named classes/functions, e.g. `PaymentService.validate` or `outer.inner`. | Parameter syntax plus occurrence. Decorators and runtime rebinding do not prove symbol identity. |
| JavaScript/JSX | Existing named declarations, generators, class/object `method_definition`, and `variable_declarator` with arrow/function expression. Named lexical ancestors are joined. Anonymous expressions without a captured declarator remain unmodeled. | Parameter syntax plus occurrence. |
| TypeScript/TSX | JavaScript forms plus `function_signature` and `method_signature` for overload and interface declarations. Class and interface scopes are included. Bodyless signatures are returned as `declarations` and get no ID; implementations are `functions`. | Typed parameter syntax plus occurrence. Return type is not part of the key; identical parameter syntax uses occurrence. |
| Go | Existing functions and methods; method receiver type is prepended, e.g. `Client.Send`. | Parameter syntax plus occurrence. Pointer/value receiver spelling is not separately encoded when the receiver type name is the same. |
| Java | Existing methods with bodies and constructors; enclosing classes are prepended, e.g. `Client.send`, `Client.Client`. | Parameter syntax plus occurrence, distinguishing ordinary overloads. Abstract declarations without bodies remain outside the current capture query. |

## Calls and uncertainty

Calls are attributed to the innermost captured definition **only when the call expression is inside its Tree-sitter body**. Syntax such as `self.check`, `api.call`, and receiver-qualified method calls is retained as evidence; the callee itself is left unresolved. A call inside a nested captured function belongs to that nested function. A call in a default argument, at file scope, or inside an uncaptured anonymous function/lambda is put in `unattributed_calls`. This does not resolve dynamic dispatch, imports, overload targets, cross-file calls, or the true callee node.

## Graph persistence (CG-002B)

`app/ingestion/graph_ingestion.py` writes the parsed functions to Neo4j; `app/ingestion/graph_records.py` builds the records and resolves calls, and `app/graph/writer.py` runs the writes:

| Entity | Identity | Notes |
| --- | --- | --- |
| `Function` | `entity_id` (unique constraint `function_entity_id`), always written with `repo_name` | Stores `name` for display plus `qualified_name`, `file_path`/`file`, `language`, `signature`, `definition_discriminator`, source range, `raw_code`, `embedding`, and `ambiguous_calls`. `File-[:DEFINES]->Function`. |
| `ExternalFunction` | `(repo_name, name)` | A callee name with no matching definition in the repository. It carries `external`/`is_external = true` and **no** `Function` label, so it never merges with a definition or joins GDS clustering. |
| `CALLS` | one edge per (caller, target) | `resolution`, `call_count`, `source_file`. |

- **IDs.** The writer accepts only `IdentifiedFile` records, so every path is repository-relative and every function has its `entity_id`. A file identified for a different repository than the one being written is rejected. Declaration-only TypeScript overloads are never identified, so they are not persisted.
- **Calls.** Only the call sites in each function's `calls` are used. The file-wide `outgoing_calls` is no longer copied onto every function, and `unattributed_calls` are not persisted. Each callee name is resolved to exactly one definition, trying in order:
  1. the nearest enclosing lexical scope in the caller's file (`lexical_scope`);
  2. a unique same-file name (`same_file`);
  3. a unique repository-wide name (`repository_unique`).

  A name that matches several definitions at the first step that finds any matches gets no edge; it is listed in the caller's `ambiguous_calls`. A name with no match becomes an `ExternalFunction` call. This resolution is name-based inference, not binding analysis.
- **Full ingest** (`rebuild_repository_graph`) deletes the repository's nodes and rebuilds them. This is also the migration path for graphs written by the old name-keyed writer. Do not backfill `entity_id` onto legacy nodes. The GitHub ingest endpoint aborts before writing if any supported file fails to parse, so a partial parse never replaces a graph.
- **Incremental ingest** (`apply_repository_changes`, used by the webhook) treats parsed files and `deleted_file_paths` as a change set. The webhook accepts only complete, non-forced push events, fetches changed files at the push's `after` commit, and writes nothing if any fetch or parse fails. The writer then:
  - leaves the repository's full-source token baseline unchanged, since a changed-file subset isn't a repository total;
  - reads the other files' definitions so call resolution sees the whole repository.
  - It deletes Functions in the affected files whose IDs disappeared, including legacy nodes without an `entity_id`, and deletes removed File nodes.
  - It rebuilds outgoing `CALLS` from the changed files and drops orphaned `ExternalFunction` nodes.
  - Surviving IDs keep their incoming edges, for example after a body-only edit.
  - Limitation: calls in unchanged files are not re-resolved. A newly added definition does not take over an existing external or ambiguous call until the next full ingest.
- **Clustering.** Leiden (`app/communities/clustering.py`) works on more than the resolved Function-to-Function calls. Those alone leave most functions isolated, which gives each its own community. The projection adds two kinds of undirected links: `File-[:DEFINES]->Function`, and calls to `ExternalFunction` nodes. The final community ID is written to `Function` nodes only. Each run logs function, projection and community counts plus the singleton ratio, and warns when the ratio is above 25%. Communities with fewer than 3 functions get no LLM label; they are pooled into one `Ungrouped` community (`community_id = -1`).
- **Reads.** The graph API still uses Neo4j `elementId` for React Flow node IDs and source lookup; `data.entity_id` carries the application identity. Agent tools match by simple or qualified name and report each matching definition separately.
- **Open.** Durable references should also carry a graph revision so that deleted or re-ingested definitions can be detected. The parser ID alone cannot prove a function still exists in Neo4j. The stored graph has no Git revision either, so out-of-order or concurrent push events can apply an older change set. Run a full rebuild after a missed or out-of-order event.
