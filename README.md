# Codegraph

A repository intelligence workspace that turns a GitHub codebase into a queryable Neo4j function graph, detects architectural communities, and answers scoped code questions through a graph-aware AI agent.

Codegraph is built for the point where a repository is too large to understand by opening files one at a time. Give the dashboard a public or token-accessible GitHub repository, and the backend downloads its default branch, parses supported source files with Tree-sitter, writes a repository-scoped knowledge graph, enriches functions with embeddings, and groups the call graph into architectural communities with Neo4j Graph Data Science.

The resulting graph is both visual and conversational. The React dashboard exposes file/function relationships, source code, dependency neighborhoods, and LLM-labeled modules; a LangGraph ReAct agent answers questions using targeted Neo4j tools, opening definitions and file excerpts as needed.

## Highlights

- **Multi-language parsing:** Tree-sitter extraction for seven source extensions across Python, JavaScript/JSX, TypeScript/TSX, Go, and Java.
- **Repository-scoped graph model:** every repository, file, function, community, and query is keyed by canonical `owner/repository` context.
- **Streaming ingestion:** the API returns newline-delimited JSON progress while downloading, parsing, embedding, persisting, clustering, and labeling a repository.
- **Graph-RAG agent:** a Claude-powered LangGraph agent can search code, inspect callers, outgoing calls, external dependencies, and architectural modules, and read definitions and file excerpts within a per-question limit.
- **Semantic retrieval:** OpenAI `text-embedding-3-small` vectors are stored in a 1,536-dimensional Neo4j vector index.
- **Architectural discovery:** Neo4j GDS projects each repository's function-call graph as undirected, runs Leiden clustering, and releases the in-memory projection even when the algorithm fails.
- **Interactive graph UI:** React Flow visualization with force-directed layout, dependency highlighting, module filtering, minimap navigation, and on-demand syntax-highlighted source.
- **Incremental GitHub path:** HMAC-verified `push` webhooks with a complete change set update changed files in a FastAPI background task.
- **Focused correctness tests:** the test suite covers repository isolation, bounded database batches, source redaction from graph payloads, index creation, GDS cleanup, parser failure handling, API contracts, and frontend scoping.

## Architecture

```mermaid
flowchart LR
    User[Browser user] --> Dashboard[React + React Flow dashboard]
    Dashboard -->|NDJSON ingestion| API[FastAPI API]
    Dashboard -->|graph, source, chat, delete| API

    GitHub[GitHub API / raw content] -->|zipball or changed files| API
    Webhook[GitHub webhook] -->|HMAC SHA-256 event| API

    API --> Parser[Tree-sitter parsers]
    Parser --> ETL[Repository-scoped graph ETL]
    ETL -->|function metadata| Embeddings[OpenAI embeddings]
    ETL --> Neo4j[(Neo4j)]

    Neo4j --> GDS[Neo4j GDS Leiden]
    GDS --> Neo4j
    Neo4j -->|cluster members| Labeler[OpenAI module labeling]
    Labeler --> Neo4j

    API --> Agent[LangGraph ReAct agent]
    Agent --> Claude[Anthropic Claude]
    Agent -->|scoped Cypher tools| Neo4j
    Agent -->|query embedding| Embeddings
```

### Components

| Component | Responsibility |
| --- | --- |
| **React dashboard** | Starts ingestion, renders the repository graph, filters architectural communities, opens source for definitions and file excerpts, and submits repository-scoped questions. |
| **FastAPI backend** | Validates repository identifiers and URLs, streams ingestion progress, exposes graph/chat/source/deletion endpoints, and accepts signed GitHub webhooks. |
| **Tree-sitter parser layer** | Extracts class names, function and variable definitions with exact source spans, and call expression names from supported files without executing repository code. |
| **Neo4j persistence layer** | Stores repository, file, function, variable, call, external-function, community, embedding, source, and token-baseline data. Neo4j is the authoritative application data store. |
| **Neo4j Graph Data Science** | Builds a temporary repository-specific projection, treats call relationships as undirected for community detection, and writes Leiden community IDs back to function nodes. |
| **OpenAI enrichment** | Generates function embeddings from function name plus file path, and structured names/descriptions for detected communities. |
| **LangGraph agent** | Gives Claude three repository-scoped tools, limits how much source it can open per question, and reports which definitions and file excerpts it opened. |
| **GitHub integration** | Downloads the current default branch for full ingestion and retrieves immutable raw-file revisions for supported webhook events. |

### Data model

```mermaid
flowchart LR
    R[Repository] -->|CONTAINS| F[File]
    F -->|DEFINES| FN[Function]
    F -->|DECLARES| V[Variable]
    FN -->|CALLS| TARGET[Function / ExternalFunction]
    FN -->|IN_COMMUNITY| C[Community]

    R -. total_tokens .-> R
    F -. source_text + symbols .-> F
    FN -. raw_code + embedding .-> FN
    C -. name + description .-> C
```

The repository key is the normalized GitHub `owner/repository` name. Full ingestion replaces nodes in only that scope; graph reads, source lookup, deletion, agent tools, and community queries all include the same scope.

Module and package variables (reported as `constant`) and class or struct fields (reported as `class attribute`) are stored as `Variable` nodes. They have no embeddings and stay out of the dashboard graph and community detection. **Re-ingest existing repositories** to make these definitions available to chat.

Each `File` node keeps the whole decoded file as `source_text`: the text its definitions were parsed from. Full ingestion stores the downloaded default branch, and a webhook stores changed files at the pushed commit. The Git revision itself is not recorded. **Re-ingest repositories stored before this was added**; until then, a file has no excerpts unless a webhook has updated it, and only its definitions can be read.

Function nodes are merged by `entity_id`, a deterministic ID derived from the repository, file path, language, qualified name, and signature with its occurrence number. Same-named functions in different files, classes, or scopes therefore stay separate nodes. See [`backend/FUNCTION_IDENTITY.md`](backend/FUNCTION_IDENTITY.md).

## How repository ingestion works

```mermaid
stateDiagram-v2
    [*] --> Downloading
    Downloading --> Discovering: zipball extracted safely
    Discovering --> Parsing: supported files found
    Parsing --> Persisting: parsed records normalized
    Persisting --> Clustering: files, functions, calls written
    Clustering --> Labeling: Leiden IDs written
    Labeling --> Ready: community metadata stored

    Downloading --> Failed
    Discovering --> Failed
    Parsing --> Failed
    Persisting --> Failed
    Clustering --> Failed
    Labeling --> Failed
```

This diagram represents the streamed request lifecycle; the backend does not persist a separate ingestion-state record.

1. **Validate the repository.** `POST /api/ingest-repo` accepts only an HTTPS `github.com` repository URL. The UI also accepts `owner/repository` shorthand and converts it to that URL form.
2. **Download the default branch.** The backend requests GitHub's repository zipball without a ref, follows redirects, checks every archive member against path traversal, and extracts into a managed temporary directory.
3. **Discover source.** Files with an extension registered in [`backend/app/parsing/languages.py`](backend/app/parsing/languages.py) (`.py`, `.js`, `.jsx`, `.ts`, `.tsx`, `.go`, and `.java`) are included; supporting another language means adding one `LanguageSpec` there, a symbol reader in `backend/app/parsing/symbols`, its grammar package in `backend/requirements.txt`, and a sample in `backend/tests/test_parser_service.py`. `.git`, virtual environments, caches, `build`, `dist`, and `node_modules` directories are skipped, both here and for webhook pushes ([`backend/app/ingestion/source_discovery.py`](backend/app/ingestion/source_discovery.py)).
4. **Parse concurrently.** File work is scheduled asynchronously with at most 32 file-read slots. CPU-bound Tree-sitter parsing runs in worker threads; a per-language lock prevents concurrent use of a shared parser instance. If any discovered file cannot be read or parsed, the ingestion stops before writing to the graph.
5. **Create a token baseline.** Every readable discovered source file is counted with tiktoken's `gpt-4o` encoding, including files whose parse later fails. The total is stored on the repository node and returned when ingestion completes.
6. **Normalize and flatten.** Temporary paths become stable repository-relative paths. Parsed files are flattened into file, function, variable, and call records.
7. **Replace the repository scope.** Existing nodes for the selected repository are deleted, then records are written in bounded batches of 512 through separate Neo4j write transactions.
8. **Embed functions.** Each function is embedded from its name and file path with `text-embedding-3-small`; the code body is not part of the current embedding input.
9. **Map calls and external targets.** Unresolved targets become `ExternalFunction`-labeled nodes after the call pass.
10. **Detect and describe modules.** GDS writes Leiden IDs, then `gpt-4o-mini` produces a structured module name and one-sentence description from up to 15 function names and five file paths per community.
11. **Return the active scope.** The final NDJSON record contains `repo_name` and `total_repo_tokens`; the dashboard loads that repository's graph.

### Replacement and failure semantics

Full ingestion is **repository-scoped but not atomic as a whole**. Deletion commits every 1,000 nodes. Each file/function/variable/call micro-batch, token storage, clustering, and community replacement uses separate transactions. A failure can leave a partially deleted or rebuilt scope. Retrying deletion or restarting ingestion clears the remaining graph for that repository.

The streaming endpoint reports operational failures in its NDJSON body because response headers may already have been sent. Clients must inspect progress records for an `error` field; an HTTP `200` alone does not prove that ingestion completed.

## Static-analysis model

Codegraph deliberately uses syntax-level extraction rather than importing, compiling, or executing the target repository. The parser records:

- function, method, and constructor names supported by each grammar query;
- the exact source span for each captured definition;
- class/type names for the parse result;
- each call with the syntax of its receiver, attributed to the function whose body contains it; and
- the names each file binds: imports, exports, classes with their bases and fields, declared or directly assigned types, and local variables.

Calls are resolved from those facts alone. A call links to a repository function only through evidence, which the edge keeps as `resolution`:

| `resolution` | Evidence |
| --- | --- |
| `lexical_scope` | The name is visible at the call, or `self`/`this`/`cls` reaches a member of the class around it |
| `import` | The name was imported from the target's file, directly, through re-exports, or as a member of an imported module |
| `package` | The name is declared by another file of the same Go package |
| `receiver_type` | The receiver is known to be an instance of the class, or the class inherits the method |
| `external` | None of the above; the target is an `ExternalFunction` that carries only the called name |

A matching name is never evidence, so `session.run()` on an unknown object stays external even when the repository has one function called `run`. Imports are matched against repository paths; an import that fits several files resolves to none. When same-named definitions remain, such as Java overloads, the name goes to the caller's `ambiguous_calls` and no edge is written.

This is not a compiler-grade call graph. Dynamic dispatch, dependency injection, values taken from dictionaries, type narrowing, callbacks passed as arguments, and build configuration such as `go.mod` or `tsconfig` paths are not followed; calls that depend on them stay external or are linked to the method of the declared type. Constructing a class is recorded as an external call to its name. Classes are not represented as Neo4j nodes.

Graphs ingested before calls were resolved this way lack the stored file symbols. Ingest such a repository again; until then, webhook updates cannot link changed files to the unchanged ones.

## Graph-RAG agent

The chat endpoint invokes a repository-scoped LangGraph ReAct agent backed by `claude-sonnet-5`. The model has three tools:

| Tool | What it does |
| --- | --- |
| `search_code` | Searches stored code by name and exact text, and by meaning for queries those do not settle, with up to eight queries per call. Opens the best matches, large ones in part, and lists the locations of others. It can be limited to a file or directory. Matches in test files are not opened, only counted, or located if a query matches nothing else, unless the call includes tests or its path is a test file or directory |
| `read` | Opens whole definitions by exact name, or line ranges of files by path; up to 40 requests per call. A path without an end line opens 200 lines |
| `relations` | Lists structure without code: callers and possible callers, callees, the definitions in a file, names, file paths, external functions, and architecture modules |

Every Cypher query includes a repository predicate. The agent's tools are built per request with the validated repository name bound in code, so the model never supplies or chooses the repository scope. The system prompt tells Claude to start with `search_code`, to use `relations` for structure and architecture questions, and to describe behavior only from code it has read.

Line ranges give the agent code outside any definition, such as imports, and can cover a whole file if it fits the limit. If a name matches several definitions, the agent gets their locations and must choose one. A definition or excerpt that exceeds the remaining budget is refused in full. Smaller reads may still fit.

The backend sets the limit on source tokens per question:

```text
limit = min(16,000, 4,000 + W / 2)
```

`W` is the stored code of the files already read from plus the file being read. A file counts as its definitions when only definitions are read, and as its whole text once lines of it are read by path. A fixed limit is too generous for a question about one small file and too tight for one that spans many. This one grows as the question reaches more code, but never past 16,000. If all the stored code in those files is 8,000 tokens or less, it can be read in full. A refused read does not add its file to `W`, and code inside a definition or excerpt already opened is not sent or charged again.

Each question gets at most 15 model calls. The first must use a tool, so no answer is given before looking at the repository. The last gets no tools and must answer from what was found.

For Anthropic requests, the agent caches the tools and system prompt together and marks the growing conversation for reuse on intermediate calls. The backend logs uncached input, cache writes, cache reads, and output tokens per question.

The response lists each opened definition and file excerpt in order. Its `kind` is `function`, `constant`, `class attribute`, or `excerpt`.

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

`node_id` is the ID that `GET /api/node/{node_id}/code` takes. For an excerpt it is the `File` node, so several excerpts can share it; pass `start_line` and `end_line` as well to load the same lines. `limit_reached` is true once any read was refused for the limit, even if `definitions` is empty. `token_limit` is the final limit for this question. `turn_limit_reached` is true if the agent used all its model calls and had to answer from what it had.

Source tokens are counted with tiktoken's `gpt-4o` encoding, which only approximates Claude's tokenizer. `W` is estimated at four characters per token, so that a file's code need not be loaded, but a file never counts for less than what was read from it. The limit covers only the source of opened definitions and excerpts. The system prompt, question, other tool results, and answer also count toward billed usage.

## Dashboard

The Vite/React interface provides two coordinated workspaces:

- a repository input, streamed ingestion progress, Markdown chat, cancellation, and explicit repository deletion;
- a force-directed React Flow map with file hubs, function/external nodes, directed calls, minimap, fit/zoom controls, and a maximized graph mode;
- hover focus that dims unrelated nodes and animates adjacent edges;
- deterministic community colors, a module legend with LLM-generated descriptions, and multi-community filtering;
- a list under each chat answer of the definitions and file excerpts that were opened, linked to their source; and
- an on-demand source drawer with line numbers and syntax highlighting for every supported language.

The graph API deliberately removes `source_text`, `raw_code`, `symbols`, and `embedding` from its bulk node payload. The dashboard fetches source only when a user opens a definition or excerpt, using both the Neo4j element ID and active repository scope.

## Quick start

### Prerequisites

- Python 3.13 (the version CI tests)
- Node.js `^20.19.0` or `>=22.12.0` (required by the locked Vite toolchain)
- pnpm 11
- Docker with Docker Compose
- an OpenAI API key for ingestion embeddings and community labels
- an Anthropic API key for chat
- optionally, a GitHub token for private repositories and higher GitHub API limits

The API can start and `/health` can respond without model-provider keys, but ingestion requires OpenAI and chat requires Anthropic. Keep provider keys, the GitHub access token, and Neo4j credentials only in the backend environment; future Postman requests to Codegraph must not contain them. The GitHub webhook secret also belongs in `backend/.env`, though a local webhook-signing test may need a private copy to calculate its request signature.

### 1. Clone the repository

```bash
git clone https://github.com/singhsitanshu/Codegraph.git
cd Codegraph
```

### 2. Start Neo4j with GDS

Create `backend/.env` and set `NEO4J_PASSWORD` to a password of your choice. Compose reads it from there; no credentials are checked in.

```bash
cp backend/.env.example backend/.env
# edit backend/.env: NEO4J_PASSWORD=<your local password>
docker compose --env-file backend/.env up -d neo4j
```

The Compose service uses the tested Neo4j `2026.07.1` image, exposes Neo4j Browser on port `7474` and Bolt on `7687`, stores data in the `neo4j_data` volume, and installs the Graph Data Science (GDS) plugin. The Neo4j user is `neo4j` with the `NEO4J_PASSWORD` from `backend/.env`. Neo4j applies it only when the `neo4j_data` volume is first created; to change it later, run `ALTER CURRENT USER SET PASSWORD` in `cypher-shell` or recreate the volume with `docker compose down -v`. Docker Desktop (or another Docker daemon) must be running first.

Confirm that Bolt accepts queries and GDS is loaded before starting the API:

```bash
docker compose exec -T neo4j sh -c 'cypher-shell -u neo4j -p "${NEO4J_AUTH#neo4j/}" "RETURN 1 AS ready"'
docker compose exec -T neo4j sh -c 'cypher-shell -u neo4j -p "${NEO4J_AUTH#neo4j/}" "RETURN gds.version() AS gds_version"'
```

If the container has not finished starting, retry the checks after a few seconds. Codegraph needs GDS for Leiden community detection during ingestion; a responding Browser port alone is not enough. The development plugin install may need network access when the container first starts.

### 3. Configure and install the backend

The backend reads `backend/.env`.

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r backend/requirements-dev.txt
```

`backend/requirements.txt` pins the runtime dependencies; `backend/requirements-dev.txt` adds the test and lint tools. Use the virtual environment's `python -m pip` and `python -m pytest` so installation and test collection use the same interpreter. `backend/.env` (created in step 2) also holds the webhook secret, the optional GitHub token, and the model-provider keys for ingestion and chat:

```dotenv
GITHUB_WEBHOOK_SECRET=<long random secret, also set on the GitHub webhook>
GITHUB_TOKEN=

NEO4J_URI=bolt://localhost:7687
NEO4J_USER=neo4j
NEO4J_PASSWORD=<the password from step 2>

ANTHROPIC_API_KEY=replace-with-your-anthropic-key
OPENAI_API_KEY=replace-with-your-openai-key
```

Start FastAPI **from the backend directory** so Python resolves the `app` package:

```bash
cd backend
uvicorn app.main:app --reload
```

Startup verifies Neo4j connectivity, creates the repository/property/vector indexes, waits for them to become available, clears repository-scoped data left by earlier app sessions, and then serves on `http://localhost:8000`.

### 4. Install and start the dashboard

In another terminal:

```bash
cd frontend
pnpm install --frozen-lockfile
pnpm dev
```

Open `http://localhost:5173`, enter a repository such as `psf/requests`, and select **Ingest**.

### 5. Verify the processes

```bash
curl http://localhost:8000/health
```

```json
{"status":"ok"}
```

`/health` is a process-liveness check only; it does not query Neo4j, GitHub, OpenAI, or Anthropic. FastAPI's generated API documentation is available at `http://localhost:8000/docs`.

## Local services

| Service | Address | Purpose |
| --- | --- | --- |
| Dashboard | `http://localhost:5173` | Repository ingestion, chat, graph exploration, and source viewer |
| FastAPI | `http://localhost:8000` | API, ingestion stream, agent, and webhook receiver |
| OpenAPI UI | `http://localhost:8000/docs` | Interactive endpoint documentation generated by FastAPI |
| Neo4j Browser | `http://localhost:7474` | Local graph/database inspection |
| Neo4j Bolt | `bolt://localhost:7687` | Backend database connection |

Only Neo4j is containerized. The API and dashboard run as local development processes; the repository does not currently include Dockerfiles or a production deployment manifest for them.

## Usage

### Ingest a repository without the UI

Use `-N` so curl displays progress as records arrive:

```bash
curl -N -X POST http://localhost:8000/api/ingest-repo \
  -H 'Content-Type: application/json' \
  -d '{"url":"https://github.com/psf/requests"}'
```

The final successful record resembles:

```json
{"status":"Repository ingestion complete.","progress":100,"repo_name":"psf/requests","total_repo_tokens":123456}
```

### Read the graph

```bash
curl 'http://localhost:8000/api/graph?repo_name=psf%2Frequests'
```

The response uses React Flow-compatible `nodes` and `edges`. The query currently returns at most 200 Neo4j records, so it is a visualization window rather than an unbounded graph export.

### Ask a graph-backed question

```bash
curl -X POST http://localhost:8000/api/chat \
  -H 'Content-Type: application/json' \
  -d '{"message":"Which functions call send, and where are they defined?","repo_name":"psf/requests"}'
```

The current backend returns one JSON response after the agent completes; only repository ingestion is streamed.

### Delete one repository scope

```bash
curl -X DELETE 'http://localhost:8000/api/repositories/psf%2Frequests'
```

The dashboard exposes the same operation behind a confirmation dialog and also sends a best-effort cleanup request when the page unloads.

## API overview

| Method | Endpoint | Purpose |
| --- | --- | --- |
| `GET` | `/health` | Process-liveness response; does not check dependencies |
| `POST` | `/api/ingest-repo` | Download and replace a GitHub repository graph; streams `application/x-ndjson` |
| `GET` | `/api/graph?repo_name=owner/repository` | Return a scoped, React Flow-compatible graph window |
| `GET` | `/api/node/{node_id}/code?repo_name=owner/repository` | Fetch one scoped definition's stored source |
| `GET` | `/api/node/{node_id}/code?repo_name=owner/repository&start_line=1&end_line=9` | Fetch exact lines of one scoped `File` node |
| `POST` | `/api/chat` | Answer a scoped graph question and list the definitions and file excerpts that were opened |
| `DELETE` | `/api/repositories/{repo_name}` | Delete all graph data in one normalized repository scope |
| `DELETE` | `/api/repo` | JSON-body cleanup endpoint used by browser unload keepalive requests |
| `POST` | `/api/webhooks/github` | Verify and acknowledge a GitHub event for background processing |

Request models enforce nonblank inputs, a 10,000-character chat limit, canonical `owner/repository` identifiers, and HTTPS GitHub repository URLs.

Both forms of the code endpoint return `code`, `file_path`, and `name`. Line numbers are 1-based and inclusive, and must be given together; a missing bound, a number below 1, or an end before the start returns `422`. Lines are separated by `\n` alone, and the last one is returned without its newline. An excerpt returns `404` if the file is unknown, belongs to another repository, has no stored source, or lacks any requested line. A line range works only with a `File` ID, and a `File` ID only with a line range; other combinations return `404`. The endpoint reads the current graph, so after a webhook update an earlier range can return different lines.

## GitHub webhook path

Configure GitHub to send JSON events to:

```text
https://your-host.example/api/webhooks/github
```

The endpoint requires GitHub's `X-Hub-Signature-256` HMAC header and compares it in constant time against `GITHUB_WEBHOOK_SECRET`. Bodies that are not JSON objects receive HTTP `400`. The route parses `push` payloads into a validated change set before responding: a processable push is acknowledged with HTTP `202` and `"status": "accepted"`, then applied in a FastAPI background task. Other signed events, incomplete pushes, and pushes without supported source changes are also acknowledged with `202` (so GitHub does not retry them), but with `"status": "ignored"` and a `reason`.

For each accepted push, the backend fetches added and modified source files at the immutable `after` SHA. If a fetch or parse fails, the update stops before graph writes and the backend logs the error. A successful update removes deleted files and stale definitions, writes the changed files' source, functions, constants, and class attributes, rebuilds outgoing calls from changed files, and refreshes communities if the call graph changed.

Webhook updates keep the token baseline from the last full ingestion. They reuse current community labels when the affected files have the same function IDs, qualified names, and call targets, as after an edit to constants alone. A full ingestion reconciles calls from unchanged files to new or renamed definitions. Webhook deliveries are processed without deduplication.

## Correctness and reliability boundaries

| Mechanism | Implemented behavior | Boundary |
| --- | --- | --- |
| Repository isolation | Scope predicates are present in graph writes, reads, tools, source lookup, and deletion; tests exercise cross-repository separation. | There is no user/tenant authentication authorizing access to a scope. |
| Archive handling | Every zip member is resolved beneath the temporary extraction root before extraction. | Archive size and repository size are not limited by application configuration. |
| Database initialization | Required property and 1,536-dimension cosine vector indexes are created with `IF NOT EXISTS`; the vector index is filterable by repository, so search only ranks the requested one, and awaited once per process. | The API fails startup if Neo4j remains unreachable. |
| Bounded writes | Files, functions, variables, and calls are committed in batches of 512. | A full replacement spans multiple transactions and can be partially applied. |
| Parser failures | A full ingestion stops before writing anything if a supported file cannot be read or parsed. | Files with syntax errors still parse, with whatever Tree-sitter could recover. |
| Overlapping updates | Rebuilds, webhook updates and deletions of one repository run one at a time; different repositories run in parallel. | The lock covers one API process, and orders graph writes rather than downloads, so close-together pushes can still be applied out of order. |
| GDS cleanup | Temporary projections are dropped in a `finally` block, including algorithm/projection-consumption failures. | GDS or labeling failure fails the overall ingestion after graph records may already exist. |
| Source minimization | The bulk graph leaves out `source_text`, `raw_code`, `symbols`, and `embedding`; source requires a separate scoped lookup. The agent opens definitions and file excerpts only up to a limit per question. | The unauthenticated source endpoint still exposes stored code to any caller that can reach it. |
| Webhook authenticity | HMAC SHA-256 signatures use `hmac.compare_digest`. | There is no replay cache, delivery-ID deduplication, queue, retry store, or webhook audit table. |

## Testing

### Backend

```bash
cd backend
python -m pytest --collect-only -q
python -m pytest -q
ruff check .
```

Run these with the virtual environment activated. The backend suite combines mocked unit/API tests with live-Neo4j integration cases. If Neo4j is unavailable, the live database tests skip themselves. Set `REQUIRE_LIVE_NEO4J=1` to make every skip a failure, as CI (`.github/workflows/ci.yml`) does. Prefer a disposable database: starting the API against one deletes every repository graph in it. A missing Python import during collection means the active interpreter has not installed all of `backend/requirements-dev.txt`—it is not an expected test skip.

Key validated behaviors include:

- parser coverage across all supported extensions and exact function-source capture;
- file-level failure isolation, concurrent progress reporting, and token-baseline accounting;
- repository-scoped graph writes, reads, source lookup, agent tools, and deletion;
- one transaction per persistence micro-batch for large inputs;
- embedding batching/order validation and community structured output;
- GDS projection, Leiden write, empty-graph handling, and guaranteed projection cleanup;
- graph serialization without source bodies; and
- database index initialization and application lifecycle cleanup.

### Frontend

```bash
cd frontend
pnpm test
pnpm build
```

The Node test suite covers repository input normalization, chunked NDJSON parsing, error propagation, graph/chat scoping, source lookup, explicit and unload cleanup, deterministic community colors, and cluster selection. The production Vite build is also part of the recommended validation pass.

## Configuration

The active settings class loads `backend/.env`, is case-insensitive, ignores unknown keys, and provides development defaults for everything except credentials.

| Variable | Required for | Default | Notes |
| --- | --- | --- | --- |
| `GITHUB_WEBHOOK_SECRET` | Webhooks | empty | Webhooks return `503` until it is set. |
| `GITHUB_TOKEN` | Private repositories / higher GitHub limits | unset | Sent as a bearer token to GitHub API and raw-content requests. |
| `NEO4J_URI` | All graph operations | `bolt://localhost:7687` | Matches local Compose networking from the host. |
| `NEO4J_USER` | All graph operations | `neo4j` | Compose uses the same username. |
| `NEO4J_PASSWORD` | All graph operations | empty | `docker-compose.yml` reads the same value via `--env-file backend/.env`. |
| `ANTHROPIC_API_KEY` | Chat | empty | The active model is currently hard-coded to `claude-sonnet-5`. |
| `OPENAI_API_KEY` | Ingestion and semantic search | empty | Used by `text-embedding-3-small` and `gpt-4o-mini`. |
| `CORS_ORIGINS` | Browser access from the dashboard | `["http://localhost:3000","http://localhost:5173"]` | JSON list of allowed dashboard origins. |

The frontend reads its API base from `VITE_API_BASE` (see `frontend/.env.example`), defaulting to `http://localhost:8000`; Vite proxies relative `/api` requests to the same backend during development. A dashboard served from another origin must also be listed in the backend's `CORS_ORIGINS`.

## Repository structure

```text
Codegraph/
├── backend/
│   ├── app/
│   │   ├── agent/          # LangGraph tools, agent orchestration, and its graph queries
│   │   ├── communities/    # Leiden clustering, community storage, and LLM labeling
│   │   ├── database/       # Shared Neo4j driver and error mapping
│   │   ├── embeddings/     # Embedding model constants, generation, and local cache
│   │   ├── graph/          # Neo4j schema, graph writes and reads, dashboard graph view
│   │   ├── ingestion/      # GitHub download, source discovery, call resolution, graph ingestion, progress
│   │   ├── parsing/        # Language registry, tree-sitter parser, file symbols, and function identity
│   │   ├── repositories/   # Validated GitHub repository names and URLs
│   │   ├── webhooks/       # GitHub webhook route, signature check, push events, and pipeline
│   │   ├── config.py       # Backend settings
│   │   ├── tokens.py       # Token counting shared by ingestion and the agent's source limit
│   │   ├── workers.py      # Checkout work in threads that finishes before its caller unwinds
│   │   ├── http_errors.py  # Neo4j failures as HTTP errors, shared by routes
│   │   └── main.py         # ASGI entrypoint: lifespan, CORS, and feature routers
│   ├── tests/              # Backend unit/API/integration tests
│   ├── ingest_local_repo.py # Ingest a local checkout without the API
│   ├── requirements.txt    # Pinned runtime dependencies
│   └── requirements-dev.txt # Adds test and lint tools
├── frontend/
│   ├── src/
│   │   ├── features/
│   │   │   ├── chat/       # Chat panel, messages, composer, and streamed answers
│   │   │   ├── code/       # Source drawer
│   │   │   ├── graph/      # Graph canvas, legend, layout, highlighting, and community colors
│   │   │   └── repository/ # Repository form and ingestion state
│   │   ├── shared/         # Backend client, API base resolution, and icons
│   │   ├── App.jsx         # Dashboard shell wiring the features together
│   │   └── main.jsx        # React entrypoint
│   ├── package.json
│   └── pnpm-lock.yaml
└── docker-compose.yml      # Local Neo4j + GDS service
```

The `backend/` and `frontend/` directories form the full application.

## Security and data handling

- The ingestion URL validator restricts downloads to HTTPS GitHub repository URLs, and archive extraction rejects paths outside its temporary directory.
- GitHub webhook payloads are authenticated with a shared HMAC secret. Other API routes have **no authentication or authorization**.
- Private-repository source can be downloaded with `GITHUB_TOKEN`, stored in Neo4j as `raw_code` and as whole files in `source_text`, and returned through the source endpoint. Do not expose this API publicly without an access-control layer.
- OpenAI receives function names/file paths for embeddings and community labeling. Anthropic receives the user's question plus the tool outputs selected during the agent run, which can include any stored source code. Review provider policies before ingesting sensitive repositories.
- Neo4j Browser and Bolt are bound to host ports with checked-in development credentials. Treat the Compose file as local-only.
- CORS permits the configured localhost dashboard origins; CORS is a browser policy, not an authorization boundary.
