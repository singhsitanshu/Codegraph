# Function identity parser contract (CG-002)

This is the parser contract for function identity. Since CG-002B the Neo4j writer persists these IDs and merges `Function` nodes by `entity_id`; see [Graph persistence (CG-002B)](#graph-persistence-cg-002b).

## Parsed output

`CodeParser.parse_file(path, source)` returns a frozen `ParsedSource` (`app/parsing/parse_results.py`) with the file's `file_path` (as given, possibly a temporary absolute path), `language`, `defined_classes`, `functions`, `declarations`, `unattributed_calls`, the file-wide `outgoing_calls`, the whole file as `source_text`, and the file's `symbols`. It has no repository identity yet.

- `functions` holds `ParsedFunction` records: executable definitions with a body. Each has `name`, `qualified_name`, `signature`, `definition_discriminator`, source span, `raw_code`, and the `calls` attributed to its body.
- `declarations` holds `FunctionDeclaration` records with the same metadata but no body and no calls. These are declaration-only TypeScript overload and interface method signatures; their `raw_code` is the declaration.
- Each call is a `CallSite` with `name`, `syntax`, its source span, the `receiver` it was called on (`None` for a bare name), and the index of the `scope` it appears in. The parser does not resolve the target.
- `symbols` (`app/parsing/symbols/records.py`) lists the scopes of the file with the imports, variables, functions and classes each one binds, plus the file's exports and package. Types and values are short expressions over the file's own names, such as `Client{}` for an instance of `Client`. One reader per language in `app/parsing/symbols` produces them. They are not part of any identity.
- `source_text` is the file decoded as UTF-8, with invalid bytes replaced. Only `\n` separates its lines, so they match the line numbers of the records above. It is not part of any identity either.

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
                         end_line=45, start_column=8, end_column=25,
                         receiver="self", scope=2),
            ),
            entity_id="fn:v1:<64 lowercase SHA-256 hex characters>",
        ),
    ),
    source_text="...",  # the whole file
    symbols=FileSymbols(family="python", ...),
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

Calls are attributed to the innermost captured definition **only when the call expression is inside its Tree-sitter body**. Syntax such as `self.check`, `api.call`, and receiver-qualified method calls is retained as evidence; the callee itself is left unresolved. A call inside a nested captured function belongs to that nested function. A call in a default argument, at file scope, or inside an uncaptured anonymous function/lambda is put in `unattributed_calls`. Attribution alone says nothing about the callee; see [Call resolution](#call-resolution).

## Graph persistence (CG-002B)

`app/ingestion/graph_ingestion.py` writes the parsed functions to Neo4j; `app/ingestion/graph_records.py` builds the records, `app/ingestion/call_resolution.py` resolves calls, and `app/graph/writer.py` runs the writes:

| Entity | Identity | Notes |
| --- | --- | --- |
| `Function` | `entity_id` (unique constraint `function_entity_id`), always written with `repo_name` | Stores `name` for display plus `qualified_name`, `file_path`/`file`, `language`, `signature`, `definition_discriminator`, source range, `raw_code`, `embedding`, and `ambiguous_calls`. `File-[:DEFINES]->Function`. |
| `File` | `(repo_name, path)` | `source_text` holds the whole file its definitions were parsed from. The graph API never returns it; the code endpoint and the agent read line ranges of it. `symbols` holds the file's names in a versioned JSON form for later incremental updates. It leaves out function bodies, and the graph API and agent never return `symbols`. |
| `ExternalFunction` | `(repo_name, name)` | A callee name that no evidence ties to a definition in the repository. It carries `external`/`is_external = true` and **no** `Function` label, so it never merges with a definition or joins GDS clustering. |
| `CALLS` | one edge per (caller, target) | `resolution`, `call_count`, `source_file`. |

- **IDs.** The writer accepts only `IdentifiedFile` records, so every path is repository-relative and every function has its `entity_id`. A file identified for a different repository than the one being written is rejected. Declaration-only TypeScript overloads are never identified, so they are not persisted.
- **Calls.** Only the call sites in each function's `calls` are used. The file-wide `outgoing_calls` is no longer copied onto every function, and `unattributed_calls` are not persisted. See [Call resolution](#call-resolution) for how each one finds its target.
- **Full ingest** (`rebuild_repository_graph`) deletes the repository's nodes and rebuilds them. This is also the migration path for graphs written by the old name-keyed writer, and for `File` nodes stored without `source_text`. Do not backfill `entity_id` onto legacy nodes. The GitHub ingest endpoint aborts before writing if any supported file fails to parse, so a partial parse never replaces a graph.
- **Incremental ingest** (`apply_repository_changes`, used by the webhook) treats parsed files and `deleted_file_paths` as a change set. The webhook accepts only complete, non-forced push events, fetches changed files at the push's `after` commit, and writes nothing if any fetch or parse fails. The writer then:
  - leaves the repository's full-source token baseline unchanged, since a changed-file subset isn't a repository total;
  - reads the definitions and stored `symbols` of the other files that the calls lead to, so changed files resolve exactly as in a full rebuild. Files whose stored symbols are missing, malformed or in another format version are logged and never linked to; ingest the repository again to restore those links.
  - It deletes Functions in the affected files whose IDs disappeared, including legacy nodes without an `entity_id`, and deletes removed File nodes.
  - It rebuilds outgoing `CALLS` from the changed files and drops orphaned `ExternalFunction` nodes.
  - It replaces the `source_text` of the changed files with the text at that commit. Unchanged files stored without it stay without it until the repository is ingested again.
  - Surviving IDs keep their incoming edges, for example after a body-only edit.
  - It keeps the current communities when the affected files have the same functions, qualified names and call targets.
  - Limitation: calls in unchanged files are not re-resolved, so their links can be incomplete or wrong until the next full ingest. A new definition does not take over an existing external or ambiguous call. A changed re-export, return type, field type or base class, a new override, or a second definition of a name can leave a link to a function the call no longer reaches.
- **Clustering.** Leiden (`app/communities/clustering.py`) works on more than the resolved Function-to-Function calls. Those alone leave most functions isolated, which gives each its own community. The projection adds two kinds of undirected links: `File-[:DEFINES]->Function`, and calls to `ExternalFunction` nodes. An external node named like a function of the repository is left out: it collects unrelated calls whose target is unknown, such as every `get`. The final community ID is written to `Function` nodes only. Each run logs function, projection and community counts plus the singleton ratio, and warns when the ratio is above 25%. Communities with fewer than 3 functions get no LLM label; they are pooled into one `Ungrouped` community (`community_id = -1`).
- **Reads.** The graph API still uses Neo4j `elementId` for React Flow node IDs and source lookup; `data.entity_id` carries the application identity. Source lookup takes a definition's ID, or a `File` ID with an inclusive `start_line` and `end_line`. A changed file keeps its node, so an old range can return new text. The agent's `read` and `relations` tools match functions by simple or qualified name and keep same-named definitions apart.
- **Open.** Durable references should also carry a graph revision so that deleted or re-ingested definitions can be detected. The parser ID alone cannot prove a function still exists in Neo4j. The stored graph has no Git revision either, so out-of-order or concurrent push events can apply an older change set. Run a full rebuild after a missed or out-of-order event.

## Call resolution

`CallResolver` in `app/ingestion/call_resolution.py` links a call only when the syntax shows what is called. `app/ingestion/module_resolution.py` maps imports to files. The edge's `resolution` names the evidence:

1. **Bare name.** The innermost visible scope that binds the name decides. A parameter or local variable of that name hides every outer function. Bodies of Python and JavaScript classes are not visible from their methods; members of enclosing Java classes are, including inherited ones. A name bound at the top of the file gives `lexical_scope`, one bound by an import gives `import`. Go then looks in the other files of the package (`package`).
2. **`self`, `this`, `cls`, `super`.** The enclosing class (`lexical_scope`), then its bases in lookup order, through imports (`receiver_type`). Python's `super(Class, self)` starts after `Class`. Go takes the member at the shallowest embedding depth; two at that depth give no link.
3. **Member of a module or type.** `module.f()` is `import`. `Class.method()` and `instance.method()` are `receiver_type`. An instance's type comes from an annotation, a constructor call, a declared or directly returned type, a field, a `with` target, or an element of an annotated collection. A variable given different types has no known type, and `a or B()` has one only when both sides agree. Type parameters are not classes, and reading a Python attribute that holds a descriptor gives an unknown value.
4. **Anything else** is external. There is no fallback to names.

Only top-level definitions, and members of top-level classes, can be reached from another file. A JavaScript or TypeScript import reaches only what the module exports, and `import *` in Python respects a literal `__all__`. Re-exports are followed through `__init__.py`, `export ... from` and `export *`, visiting each module once. A value that depends on itself, or on a chain of more than 40 others, is unknown wherever the evaluation starts, so the result never depends on the order of the calls. An unknown base class before the class that defines a method hides that method, because it may define the name too.

Module specifiers resolve against repository paths only, and never to more than one candidate:

| Language | Rule |
| --- | --- |
| Python | Relative imports from the package. Absolute imports from the importer's ancestor directories that are not packages, and their `src`, `lib` and `python` directories. Standard library names, and files that themselves import the same name, are external. |
| JavaScript/TypeScript | Relative paths with the usual extensions and `index` files; `./x.js` also finds `x.ts`. `@/` and `~/` are tried from ancestor directories and their `src` and `app`. Other bare specifiers are external. |
| Go | The path after `owner/name` of the repository, otherwise the longest path suffix that matches one directory. Without an alias, the package clause of that directory gives the name. |
| Java | Package plus class name, including nested classes, static and on-demand imports. |

Several definitions of one name, such as Java overloads or Go files for different platforms, are listed in the caller's `ambiguous_calls`; no edge is written.

Known limits:

- A method link names the definition selected by the declared type, not the override that runs. This holds for Java and Go interfaces and for annotated Python and TypeScript receivers alike. Narrowing with `isinstance` or `typeof` is not followed.
- A name stands for one value. In `for write, rows in ((graph.write_a, a), (graph.write_b, b)): write(rows)`, the call to `write` stays external although each target is written out.
- A Python class body that uses a name bound earlier in the same body, such as a nested class or an alias of a method, gives an unknown value.
- Decorators are assumed to keep the function they wrap, and members assigned to a class from outside it are not seen.
- `require("./a").f()` is not linked unless the module or `f` is first bound to a name.
