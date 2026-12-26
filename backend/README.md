# Repository-scoped backend

Run this backend from the `backend` directory so Python resolves the intended
`app` package:

```bash
uvicorn app.main:app --reload
```

## Ingest or re-ingest a repository

Repository nodes are scoped by the canonical `owner/repository` value returned
by the ingestion endpoint. After a complete parse succeeds, calling the
endpoint replaces that repository's scoped graph through multiple bounded
Neo4j transactions. This removes files/functions deleted upstream without
touching other repositories, but a failure partway through can leave a partial
replacement. Webhook writes remain incremental.

```bash
curl -X POST http://localhost:8000/api/ingest-repo \
  -H 'Content-Type: application/json' \
  -d '{"url":"https://github.com/psf/requests"}'
```

The downloader reads the repository's current `default_branch` from GitHub,
so the endpoint works with `main`, `master`, or another configured branch.
Set `GITHUB_TOKEN` in `.env` for private repositories and higher API limits.
Set `OPENAI_API_KEY` as well; ingestion batches function metadata through
`text-embedding-3-small` and stores the resulting vectors for semantic search.
Repositories ingested before this feature must be re-ingested to populate their
function embeddings.

Each `File` node stores the whole decoded file as `source_text`. Full ingestion
writes it for every file, and a webhook for the files it changes. Re-ingest
repositories stored before this was added; until then, files without it have no
excerpts.

The Neo4j server must also have a compatible Graph Data Science plugin
installed. After dependencies are written, ingestion projects only the active
repository's function-call graph, runs Leiden community detection, writes each
function's `leiden_community`, and drops the temporary in-memory graph.
The included development `docker-compose.yml` installs and allows the GDS
procedures. Recreate the Neo4j service once after pulling this change:

```bash
docker compose --env-file backend/.env up -d --force-recreate neo4j
```

## Ingestion performance

One walk of the syntax tree finds the function around each call and the scopes
around each variable. Target resolution indexes the repository's symbols once and
remembers what each name resolved to. Unresolved calls use separate indexed Function
and File lookups in Neo4j. These paths preserve the identity and ambiguity rules
without repeatedly scanning every definition or node.

Embedding inputs are deduplicated across all definitions in an ingestion. Requests
contain up to 512 unique inputs with at most four requests in flight; Neo4j writes
remain bounded independently. Separate function entities can reuse an identical
vector without sharing an identity. A local SQLite cache keyed by embedding model,
dimensions, and exact normalized input persists across full graph rebuilds and
backend restarts. It defaults to `backend/.cache/embeddings.sqlite3`; override
`EMBEDDING_CACHE_PATH` with a writable path, or set it to an empty string to disable
the cache. A changed input/model/dimension triggers fresh embedding generation.
Cache failures are logged and fall back to normal generation. Cache files can be
removed to reclaim disk space; this only makes the next ingest regenerate vectors.

Single-function communities receive labels from their qualified function name and
file path without an AI request. Other communities are labeled eight per request,
with at most four concurrent requests. Required structured response keys bind each
label to its community. All labels are stored together after successful generation.

The ingestion stream reports completed function and dependency counts. Backend
logs also report time spent preparing records, embedding/writing functions,
writing dependencies, clustering, and labeling. These timings help distinguish
local work from Neo4j and external API latency when investigating a slow ingest.

The measured `tiangolo/fastapi` ingestion fell from 123.0 seconds to 28.8 seconds
with an empty cache. Full re-ingestion in a new process took 30.9 seconds and made
no embedding requests. See [the benchmark report](benchmarks/FASTAPI_INGESTION.md)
for raw measurements, graph verification, and the reproduction command.

## Source the agent may read

The agent has three tools, built in `app/agent/graph.py`:

- `search_code` searches by name and exact text, and by meaning for queries those
  do not settle. It opens the best matches, large ones in part. Matches in test
  files are not opened, only counted, or located if a query matches nothing else,
  unless `include_tests` is set or `path` is a test file or directory.
- `read` opens definitions by exact name, or line ranges of files by path.
- `relations` lists structure, such as callers and file contents, without code.

The source it may open for one question is limited to
`min(16,000, 4,000 + W / 2)` tokens, where `W` is the stored code of the files it
has read from. A file counts as its definitions when only those are read, and as
its whole text once lines are read by path. The limit adapts because a question
about one small file needs little source and one that spans many files needs more.
A definition or excerpt that does not fit is refused whole. The rule is in
`app/agent/source_reading.py`.

A question gets at most `MAX_MODEL_CALLS` (15) model calls, set in
`app/agent/graph.py`: the first must use a tool, and the last gets no tools and
must answer. To try another chat model, change `_get_code_model` there; it must
accept a forced first tool call (`tool_choice="any"`).

The response lists what was opened:

```json
{
  "response": "...",
  "source": {
    "definitions": [
      {
        "node_id": "4:abc:12",
        "name": "Session.send",
        "kind": "function",
        "file_path": "src/sessions.py",
        "start_line": 10,
        "end_line": 42,
        "tokens": 312
      },
      {
        "node_id": "4:abc:7",
        "name": "sessions.py:1-9",
        "kind": "excerpt",
        "file_path": "src/sessions.py",
        "start_line": 1,
        "end_line": 9,
        "tokens": 48
      }
    ],
    "tokens_used": 360,
    "token_limit": 5000,
    "limit_reached": false,
    "turn_limit_reached": false
  }
}
```

`kind` is `function`, `constant`, `class attribute` or `excerpt`. The `node_id` of
an excerpt is its `File` node, which several excerpts can share. To load the code:

```text
GET /api/node/{node_id}/code?repo_name=owner/repository
GET /api/node/{node_id}/code?repo_name=owner/repository&start_line=1&end_line=9
```

The first form takes a definition and the second a `File`. Lines are 1-based,
inclusive and separated by `\n` alone. An invalid or incomplete range returns
`422`; a file without stored source, or without all of those lines, returns `404`.
The endpoint reads the current graph, so a webhook update can change what an old
range returns.

`limit_reached` is true once any read was refused for the limit, and
`turn_limit_reached` once the last model call was used. Source tokens are
counted with the `gpt-4o` tiktoken encoding, which only approximates Claude's
tokenizer, so this caps our count of source, not billed usage. `W` is estimated
at four characters per token, but is never less than what was read.

## Extending the backend

Each feature is a package under `app/`. To add one, give it a `routes.py` with
an `APIRouter` and include that router in `app/main.py`. A module that queries
Neo4j must be listed in `PERSISTENCE_MODULES` in `tests/test_layering.py`,
which rejects database access, FastAPI imports and import cycles elsewhere.

To add a language, add one `LanguageSpec` in `app/parsing/languages.py`, a
symbol reader in `app/parsing/symbols` for how it binds names, its grammar package in `requirements.txt` and a sample in
`tests/test_parser_service.py`. The grammar must expose `parameters` and `body`
fields on its function definitions.

## Ingest a local checkout

```bash
python ingest_local_repo.py /path/to/checkout owner/repository
```

This replaces the graph stored for `owner/repository`. Do not run it while the
API is updating the same repository: they do not share a lock. Restarting the
API clears it, like every other stored graph.

## Legacy unscoped Neo4j data

Nodes created before repository scoping cannot be assigned safely because they
do not retain enough ownership metadata. Re-ingest each repository with the
endpoint above; this creates fully scoped replacement nodes without exposing
legacy nodes to repository-scoped agent queries.

After verifying every required repository has been re-ingested, legacy nodes
can be removed in Neo4j Browser:

```cypher
MATCH (node)
WHERE (node:File OR node:Function) AND node.repo_name IS NULL
DETACH DELETE node
```

This deletion is intentionally manual because automatically guessing ownership
for existing nodes could mix tenant data.
