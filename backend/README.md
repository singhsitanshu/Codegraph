# Repository-scoped backend

Run this backend from the `backend` directory so Python resolves the intended
`app` package:

```bash
uvicorn app.main:app --host 127.0.0.1 --port 8000 --workers 1
```

The backend serves one local user from one worker process. Keep it on the loopback
address. Each restart clears the stored graphs and waiting questions, so `--reload` suits backend
development only. The [macOS app](../desktop/README.md) runs this backend itself and keeps
its graphs.

## Pair Codex or Claude Code

This applies to the browser dashboard. In the macOS app the backend finds the signed-in
clients and starts one when a question is sent, without these commands or a setup code.

Questions are answered by the user's own Codex or Claude Code through the MCP server
at `http://127.0.0.1:8000/mcp`. The backend has no provider login and does not choose
the model. With the virtual environment activated, run from this directory:

```bash
python -m app.pairing pair codex      # or claude: authorize the client, once
python -m app.pairing connect codex   # or claude: open it for each launched question
python -m app.pairing run codex       # or claude: open it yourself, to sign in or for API-only questions
python -m app.pairing revoke codex    # or claude: remove its access
```

`pair` keeps the client's token in a private file under `~/.config/codegraph` and
registers a `codegraph` MCP server through the client's own CLI. `pair` and `connect`
take `--port` if the API does not use 8000.

`connect` runs a companion in the foreground and prints a random 128-bit setup code
once. The user enters the code in the dashboard, which exchanges it for a launch token
held only in memory. The code works once, within five minutes. Each client can
have one connected companion. After that:

1. Each question the user launches opens one interactive client session in the
   companion's terminal, but only after the page's first `POST /api/handoff/poll`. That
   poll shows that the page received the question. Without it the question expires after
   30 seconds and frees the companion.
   Manual questions need no such poll. A fixed prompt, passed as an argument, names the
   question ID.
2. The client calls `get_question`, `search_code`, `read`, `relations`, and
   `submit_answer`. The user answers its permission prompts in the terminal.
3. The companion closes the session when the question is answered, cancelled, or
   expired, when it loses the API, or on Ctrl-C. A client that exits without answering
   fails the question.

Only one launched question per client can be active. The dashboard always sends a launch
token and never shows a prompt to copy. Only API clients such as Postman can omit the
token; the user then opens the client with `run` and gives it the question ID. A failed
launch never becomes such a manual question or a paid API call.

The dashboard uses these requests:

| Request | JSON body | Response |
| --- | --- | --- |
| `GET /api/handoff/status` | none | `{"paired":{"codex":bool,"claude":bool},"paid_api":bool,"embedding_mode":"local"\|"openai"\|"lexical"}` |
| `POST /api/handoff/connect` | `client`, `code` | `launch_token`, once |
| `POST /api/handoff` | `client` (`codex` or `claude`), `repo_name`, `message`, optional `launch_token` | `question_id`, `poll_token`, `expires_in` (seconds) |
| `POST /api/handoff/poll` | `question_id`, `poll_token` | `{"status":"pending"}`, or `status` `answered` with `response` and `source`; `409` with a `detail` if the question failed, which is final |
| `POST /api/handoff/cancel` | `question_id`, `poll_token` | Cancels the question |

`embedding_mode` names what can currently compare code by meaning: the local model,
OpenAI in paid API mode, or nothing (`lexical`). It does not say whether a repository
was ingested with embeddings.

The companion sends the pairing token as `Authorization: Bearer` with these:

| Request | JSON body | Response |
| --- | --- | --- |
| `POST /api/handoff/companion/start` | `code` | `companion_token` |
| `POST /api/handoff/companion/tick`, every second | `companion_token`, optional `exited_id` | `question_id` of the active question once it was polled, or `null` |
| `POST /api/handoff/companion/stop` | `companion_token` | Ends the connection |

`exited_id` reports that the session for that question ended. Handoff routes and `/mcp`
answer only requests from this computer. Never log setup codes or tokens.

Provider plan limits and charges apply to the client's work, and the source it reads
goes to its provider. The client starts with shell access
off and approval prompts on, though the macOS app
[allows Codegraph's tools in advance](#in-the-macos-app). These are its own options, not a
sandbox that the backend enforces. See
[limits, privacy, hosting terms, and the reasons for this design](../README.md#asking-questions-with-codex-or-claude-code).

### In the macOS app

The app needs no pairing, setup code, or MCP registration. `GET /api/handoff/status` adds
`desktop_clients`, with one of these for `codex` and `claude`:

| State | Meaning |
| --- | --- |
| `ready` | Installed, and its own status command reports a ChatGPT sign-in or a Claude subscription |
| `missing` | Not found on `PATH` or in the usual install folders |
| `signed_out` | Installed, but not signed in |
| `unsupported` | Signed in with an API key or another account type, or too old |
| `unknown` | The status command failed, took too long, or gave an answer that was not understood |

`POST /api/handoff` without `launch_token` then checks the chosen client again, answers
`409` with what to do if it is not ready, and starts it on the page's first poll. Just
before the start it checks once more. If the client is no longer ready, or its program or
the place of its sign-in changed since the question was asked, the question fails and
nothing starts:

- **Codex** runs `codex exec` in the background with a read-only sandbox, without a shell,
  web search, or subagents. It ignores the user's Codex settings, including the chosen
  model and other MCP servers, and may use only Codegraph's tools.
- **Claude Code** runs as itself in a pseudo-terminal that the page shows. `--restricted`
  removes its tools that run commands and ignores the user's settings files, and `--tools`
  leaves only tool search besides Codegraph's tools. Its own per-launch permission options
  allow exactly `get_question`, `search_code`, `read`, `relations`, and `submit_answer` on
  the `codegraph` server, so these do not prompt. Codegraph saves no permission rule and
  allows no other tool in advance. Claude Code can still ask whether to trust the workspace folder on
  first use, or show prompts that managed settings require. The user answers those in the
  terminal; nothing answers for them.

`POST /api/handoff/terminal` takes `question_id`, `poll_token`, `cols` (2 to 500), `rows`
(2 to 200), and `input` (Base64, up to 64 KiB decoded). It returns at once with `output`,
the Base64 of everything printed since the last call, at most 256 KiB. The output is empty
until the client has started. While more waits, Claude Code pauses. The answer is `404`
once the question is over, `409` if the question has no terminal, and `429` if the client
does not read what is typed. Terminal contents are never logged or stored.

Each session gets its own token in its environment. It reaches one question and stops
working when that question is answered, cancelled, or expired, which also ends the client
and everything it started. Each client answers one question at a time.

Limitations:

- **Which client runs:** the first one found is used, even if another is newer or signed
  in differently. The order is the app's `PATH` (only macOS's own folders),
  `/opt/homebrew/bin`, `/usr/local/bin`, `/Applications/Codex.app`, `~/.local/bin`, then
  the folders of other installers and package managers listed in `app/desktop_clients.py`,
  and last nvm's newest Node version.
- **Proxies and certificates:** the app does not pass on variables such as `HTTPS_PROXY`,
  `SSL_CERT_FILE`, or `NODE_EXTRA_CA_CERTS`, and proxy or certificate settings in the
  clients' own settings files are ignored. On a network that needs them, a client can be
  `ready` and still fail to reach its provider. The developer setup above does pass these
  variables on.
- **Custom sign-in folders:** `CODEX_HOME` and `CLAUDE_CONFIG_DIR` are ignored.
- **Last moment:** a sign-in that changes in the instant between the last check and the
  client reading it is not noticed.

## Local embeddings

`ENABLE_LOCAL_EMBEDDINGS` defaults to `true`. While `ENABLE_PAID_API` is `false`,
ingestion, webhooks, and search embed text with Qwen3-Embedding-0.6B (1,024
dimensions) through Ollama at the fixed address `http://127.0.0.1:11434`:

```bash
ollama pull qwen3-embedding:0.6b
```

The backend never downloads the model. If Ollama or the model is unavailable, or a
request fails, ingestion and search continue with names, text, and the graph, and
never use a paid API. Ingest again after installing or updating the model. Set the
variable to `false`, restart, and re-ingest for lexical and graph search only. The
code is in `app/embeddings/local.py`. See
[setup, privacy, and limitations](../README.md#local-semantic-search).

## Paid API mode

`ENABLE_PAID_API` defaults to `false`. The backend then makes no OpenAI or Anthropic
calls, even if keys are set: embeddings are local or absent, community labels are
deterministic, and `/api/chat` returns `503`. Set it to `true` in `.env`, with both
provider keys, to use OpenAI embeddings for ingestion and search, LLM labels, and the
chat agent. Those calls are billed to your keys, and the local model is not used.
Restart and re-ingest after changing it.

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
No model-provider key is needed. Functions are embedded by the
[local model](#local-embeddings) if it is available. In [paid API mode](#paid-api-mode),
ingestion instead batches function metadata through `text-embedding-3-small`, using
`OPENAI_API_KEY`. Repositories ingested without embeddings must be re-ingested to
search them by meaning.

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

The OpenAI request sizes, AI labeling, and measurements below apply only in
[paid API mode](#paid-api-mode).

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

In paid API mode, the measured `tiangolo/fastapi` ingestion fell from 123.0 seconds to 28.8 seconds
with an empty cache. Full re-ingestion in a new process took 30.9 seconds and made
no embedding requests. See [the benchmark report](benchmarks/FASTAPI_INGESTION.md)
for raw measurements, graph verification, and the reproduction command.

## Source the legacy chat agent may read

This section describes `/api/chat`, which requires `ENABLE_PAID_API=true`.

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
