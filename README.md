# Codegraph

A repository intelligence workspace that turns a GitHub codebase into a queryable Neo4j function graph, detects architectural communities, and lets you ask scoped questions about it with your own Codex or Claude Code.

Codegraph is built for the point where a repository is too large to understand by opening files one at a time. Give the dashboard a public or token-accessible GitHub repository, and the backend downloads its default branch, parses supported source files with Tree-sitter, writes a repository-scoped knowledge graph, and groups the call graph into architectural communities with Neo4j Graph Data Science.

The resulting graph is both visual and conversational. The React dashboard exposes file/function relationships, source code, dependency neighborhoods, and labeled modules. To ask a question, you write it in the dashboard and press a button. A small companion in your terminal opens your own client (Codex signed in with ChatGPT, or Claude Code), which researches the answer through Codegraph's local MCP server. The answer then appears in the dashboard, with no prompt to copy.

Codegraph runs locally for one user. By default it makes no paid model API calls and needs no model-provider key.

**On an Apple Silicon Mac?** Build [CodeGraph.app](desktop/README.md), which runs without Docker, Ollama, or Python and keeps your repositories between sessions. It also finds your signed-in Codex or Claude Code by itself, with no pairing, setup code, or companion. The rest of this README covers developer mode.

## Highlights

- **Multi-language parsing:** Tree-sitter extraction for seven source extensions across Python, JavaScript/JSX, TypeScript/TSX, Go, and Java.
- **Repository-scoped graph model:** every repository, file, function, community, and query is keyed by canonical `owner/repository` context.
- **Streaming ingestion:** the API returns newline-delimited JSON progress while downloading, parsing, persisting, clustering, and labeling a repository.
- **Native client handoff:** one button opens your own Codex or Claude Code on a question, in a terminal you can see. The client gets a local MCP server with tools to search code, inspect relations, and read definitions and file excerpts.
- **Local semantic search:** Qwen3-Embedding-0.6B runs on your computer through Ollama, so code can be found by meaning without a paid API. Without the model, search falls back to names, text, and the graph.
- **No paid API by default:** module labels are deterministic. OpenAI embeddings, LLM labels, and the in-process chat agent run only with `ENABLE_PAID_API=true`.
- **Architectural discovery:** Neo4j GDS projects each repository's function-call graph as undirected, runs Leiden clustering, and releases the in-memory projection even when the algorithm fails.
- **Interactive graph UI:** React Flow visualization with force-directed layout, dependency highlighting, module filtering, minimap navigation, and on-demand syntax-highlighted source.
- **Incremental GitHub path:** HMAC-verified `push` webhooks with a complete change set update changed files in a FastAPI background task.
- **Focused correctness tests:** the test suite covers repository isolation, bounded database batches, source redaction from graph payloads, index creation, GDS cleanup, parser failure handling, API contracts, and frontend scoping.

## Architecture

```mermaid
flowchart LR
    User[Browser user] --> Dashboard[React + React Flow dashboard]
    Dashboard -->|NDJSON ingestion| API[FastAPI API]
    Dashboard -->|graph, source, delete| API

    GitHub[GitHub API / raw content] -->|zipball or changed files| API
    Webhook[GitHub webhook] -->|HMAC SHA-256 event| API

    API --> Parser[Tree-sitter parsers]
    Parser --> ETL[Repository-scoped graph ETL]
    ETL --> Neo4j[(Neo4j)]

    Neo4j --> GDS[Neo4j GDS Leiden]
    GDS -->|communities + deterministic labels| Neo4j
    API <-->|function text and search queries / vectors| Ollama[Local Ollama embedding model]

    Dashboard -->|create question, poll answer| API
    Companion[Companion in the user's terminal] -->|checks for a launched question| API
    Companion -->|opens one session per question| Client[Codex or Claude Code]
    User -->|watches, approves tool use| Client
    Client -->|paired MCP: get_question, search_code, read, relations, submit_answer| API
    Client -->|user's own sign-in| Provider[OpenAI or Anthropic]
    API -->|scoped Cypher| Neo4j
```

With `ENABLE_PAID_API=true`, the backend also calls OpenAI and Anthropic directly. See [Optional paid API mode](#optional-paid-api-mode).

### Components

| Component | Responsibility |
| --- | --- |
| **React dashboard** | Starts ingestion, renders the repository graph, filters architectural communities, opens source for definitions and file excerpts, creates repository-scoped questions, and shows the answers submitted by the paired client. |
| **FastAPI backend** | Validates repository identifiers and URLs, streams ingestion progress, exposes graph/handoff/source/deletion endpoints, serves MCP at `/mcp`, and accepts signed GitHub webhooks. |
| **Tree-sitter parser layer** | Extracts class names, function and variable definitions with exact source spans, and call expression names from supported files without executing repository code. |
| **Neo4j persistence layer** | Stores repository, file, function, variable, call, external-function, community, source, and token-baseline data, plus function embeddings when an embedding model is available. Neo4j is the authoritative application data store. |
| **Neo4j Graph Data Science** | Builds a temporary repository-specific projection, treats call relationships as undirected for community detection, and writes Leiden community IDs back to function nodes. |
| **MCP server** | Lets a paired client fetch a question, search and read that repository, and submit the answer. |
| **Companion** | `python -m app.pairing connect`, a foreground process that opens the native client when you launch a question and closes it when the question ends. |
| **Native client** | Codex or Claude Code, installed and signed in by the user. It chooses the model and calls its provider. |
| **Ollama (optional)** | Runs the local embedding model at `127.0.0.1:11434`. Installed and started by the user. |
| **Paid API path (off by default)** | OpenAI embeddings and module labels, and a LangGraph agent that calls Claude for `/api/chat`. |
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

The repository key is the normalized GitHub `owner/repository` name. Full ingestion replaces nodes in only that scope; graph reads, source lookup, deletion, question tools, and community queries all include the same scope.

Module and package variables (reported as `constant`) and class or struct fields (reported as `class attribute`) are stored as `Variable` nodes. They never have embeddings and stay out of the dashboard graph and community detection. **Re-ingest existing repositories** to make these definitions available to questions.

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
8. **Embed functions.** By default, functions are embedded by the [local model](#local-semantic-search). If it is unavailable, ingestion continues without embeddings. With `ENABLE_PAID_API=true`, each function is instead embedded from its name and file path with OpenAI's `text-embedding-3-small`; the code body is not part of that input.
9. **Map calls and external targets.** Unresolved targets become `ExternalFunction`-labeled nodes after the call pass.
10. **Detect and describe modules.** GDS writes Leiden IDs, then each community gets a deterministic label built from its own members. With `ENABLE_PAID_API=true`, `gpt-4o-mini` instead produces a structured module name and one-sentence description from up to 15 function names and five file paths per community.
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

## Asking questions with Codex or Claude Code

> **In the Mac app, skip this setup.** Sending a question starts Codex in the background, or Claude Code in a terminal inside the app. Neither asks before it uses Codegraph's tools. See [Ask with Codex or Claude Code](desktop/README.md#ask-with-codex-or-claude-code). The pairing, companion, and setup code below apply to developer mode, where the dashboard runs in a browser.

Codegraph does not sign in to a model provider and never asks for your ChatGPT or Claude credentials. You install Codex or Claude Code yourself, sign in through its own flow, and pair it with your local Codegraph. The client picks the model; Codegraph cannot see or change that choice.

### Set up a client

With the virtual environment activated, run these **from `backend/`**. Replace `codex` with `claude` for Claude Code.

| Command | Effect |
| --- | --- |
| `python -m app.pairing pair codex` | Allow the client to use Codegraph's MCP server. Needed once |
| `python -m app.pairing connect codex` | Start the companion that opens the client for each launched question |
| `python -m app.pairing run codex` | Open the client yourself, for its first sign-in or for [questions created through the API](#manual-questions-api-only) |
| `python -m app.pairing revoke codex` | Remove the client's access |

If the client is not signed in yet, it asks you to sign in when it opens. You can do this beforehand with `run`. For Codex, sign in with ChatGPT to use your plan. An API-key sign-in is billed at API rates instead. Codegraph starts the client with a reduced environment, so provider API keys exported in your shell are not passed on. A key saved in the client's own settings still applies.

`pair` creates a random token for that client, stores it in a private file under `~/.config/codegraph`, and adds a `codegraph` MCP server at `http://127.0.0.1:8000/mcp` to the client's user settings through the client's own CLI. Those settings refer to the token by environment variable name. This pairing is unrelated to your provider sign-in. Pairing again replaces the token, so restart the companion and any open session. If the API uses another port, pass `--port` to both `pair` and `connect`. Pairing supports macOS and Linux.

### Ask a question

1. Ingest a repository in the dashboard and keep the API running.
2. In the dashboard, choose **Codex** or **Claude Code** under **Answer with**. The panel shows the `pair` and `connect` commands for that client.
3. If the client is not paired, run the `pair` command and select **Refresh pairing**.
4. Run the `connect` command in a terminal and leave it running. It prints a setup code once.
5. Enter the code in the dashboard and select **Connect**. The code works once and expires after five minutes.
6. Write a question and select **Open in Codex** or **Open in Claude Code**. The dashboard then checks for an answer every two seconds, and its first check allows the companion to open the client, with the question already set, in its terminal. Pressing Enter in the question box does not launch anything.
7. Answer the client's own sign-in and permission prompts in that terminal.
8. The answer appears in the dashboard when the client submits it, and the companion closes that session.

Setup is needed once per connection; after that, repeat only steps 6 to 8. Every question needs its own click, and each one opens exactly one interactive session. A client can work on one launched question at a time.

**Stop** cancels the question and closes its session. Stopping the companion with Ctrl-C or losing the connection also closes it. If the client exits without submitting an answer, the question fails and is not retried; launch it again if you want another attempt. Unanswered questions expire after 30 minutes. If the page closes before its first check, no client opens and the question expires after 30 seconds.

The connection is kept only in the memory of the dashboard page and the API. Reloading the page disconnects it. To reconnect, stop the old companion with Ctrl-C, because each client can have only one, then run `connect` again and enter the new code. If the companion stopped while the page still shows it as connected, select **Connect again** first. Restarting the API also requires a new connection and drops waiting questions.

### Manual questions (API only)

For Codex and Claude Code, the dashboard always launches the client through a companion and never shows a prompt to copy. API clients such as curl or [Postman](postman/README.md#native-client-handoff) can instead create a question without a launch token. Nothing is started for such a question: you open the client with `python -m app.pairing run codex` and tell it which question ID to answer. Opening `codex` or `claude` directly does not supply the pairing token.

Codegraph never switches modes for you. A failed launch does not become a manual question or a paid API call.

### Tools the client gets

| MCP tool | What it does |
| --- | --- |
| `get_question` | Fetches the question and its repository scope |
| `search_code` | Finds code by name, exact text, and graph structure, and by meaning when embeddings are available |
| `read` | Opens definitions by exact name, or line ranges of files by path |
| `relations` | Lists structure without code, such as callers, callees, file contents, and modules |
| `submit_answer` | Sends the final answer back to the dashboard, once per question |

The repository tools are bound to the question's repository. A question allows at most 40 calls to them, and the [source limit](#source-limit) applies to what they open.

### Source limit

Each question starts with a budget of 4,000 source tokens. The budget grows by half the estimated source in the files read so far, including the candidate file when deciding whether a read fits. A file counts as its stored definitions or, once lines are read by path, as its whole text. Each file contributes up to 24,000 tokens to the estimate. The default ceiling is 16,000 source tokens per question.

To try a higher ceiling, set `SOURCE_TOKEN_LIMIT=24000` or `SOURCE_TOKEN_LIMIT=32000` in `backend/.env` and restart the API. The setting accepts integers from 16,000 through 32,000. For a desktop build, quit the app and start its executable from a terminal with the variable set.

```sh
SOURCE_TOKEN_LIMIT=24000 desktop/dist/CodeGraph.app/Contents/MacOS/CodeGraph
```

The higher ceiling applies when the question asks for broad coverage or an execution flow, using wording such as “explain the architecture” or “trace the path.” Focused questions keep the 16,000 ceiling. A single file can grow the budget to 16,000, and additional scope across files can grow it further. A refused read adds no file scope. Code already contained in a reference is neither sent nor charged again.

From `backend/`, run `python -m pytest tests/test_source_reading.py -k 'source_budget_sweep or wide_question'` to compare the ceilings locally. The sweep tries nine 4,000-token reads from distinct 8,000-token files and checks delivered tokens, refusals, and duplicate references. It uses fixed reads without a model or a database.

### Limits and billing

Questions use your account with the client's provider. Each launched question is a new session and counts as normal use. Your plan's usage limits, model access, and any extra-usage charges apply, and Codegraph can neither see nor raise them. "No paid API" means that Codegraph's backend makes no billed API calls. It does not make the client's usage free.

### Privacy and shell access

- Ingestion and graph browsing send no code to a model provider in the default mode. The local embedding model processes function text and search queries on this computer.
- When you ask a question, the client sends its provider your question and everything the tools return, **including source code**. Your provider account's data and retention settings apply. Check them before asking about a private repository.
- Codegraph starts the client in a separate workspace folder with its own tools reduced: shell access is turned off, other MCP servers are disabled, and permission prompts stay on in developer mode. Codex also gets its read-only sandbox and no web search. These limits rely on the client's own options and are **not** a security boundary that Codegraph enforces. They do not apply when you open `codex` or `claude` directly.
- **In developer mode, you approve what the client does.** Launching a question starts the client but does not answer its permission prompts. Read each one in the terminal, and refuse anything other than Codegraph's tools unless you are sure you want it.
- **In the Mac app, Claude Code uses Codegraph's tools without asking.** Each launch allows only the five [tools above](#tools-the-client-gets), for that question, through Claude Code's own options. Claude Code can still ask other things in its terminal inside the app, such as whether you trust its workspace folder the first time, or what your organization's managed settings require. Codegraph never answers those. Codex runs there in the background and cannot ask you for permission.
- Ingested code is untrusted input and may contain text written to steer an agent. Do not switch the session to a mode that bypasses approvals or the sandbox.
- The setup code lets whoever enters it first launch questions through your companion. Do not share it, or a terminal recording that shows it.
- A paired client can read any code its questions give it access to. Revoke a client you no longer use.

### Why it works this way

- **Subscriptions belong in the providers' own clients.** Anthropic's [legal and compliance page](https://code.claude.com/docs/en/legal-and-compliance) says third-party developers may not offer Claude.ai login in their applications, route requests through subscription credentials on behalf of users, or collect or store those credentials. Codegraph therefore leaves sign-in and model calls to the unmodified client, which each user installs and signs in to.
- **Codex supports ChatGPT sign-in itself.** The [Codex authentication docs](https://developers.openai.com/codex/auth/) distinguish ChatGPT sign-in for subscription access from API keys billed by usage. Codegraph does not reuse either credential.
- **MCP is supported by both clients.** See the MCP docs for [Codex](https://developers.openai.com/codex/mcp/) and [Claude Code](https://code.claude.com/docs/en/mcp). One local server can therefore serve both.
- **Every launch is explicit.** A client starts only when you send a question. In developer mode, the companion saves copying a prompt for every question, but keeps one click per question, an interactive session in the user's own terminal, and the client's own permission controls. Nothing runs hidden there. The Mac app also shows Claude Code as an interactive session, but allows Codegraph's own tools for it in advance. It runs Codex in the background, out of sight and without permission prompts.

This design is for one person using their own client on their own computer. The same Anthropic page has separate conditions for anyone who preinstalls or runs Claude Code in a product or service, including hosted sandboxes. They include agreeing to Anthropic's [Commercial Terms of Service](https://www.anthropic.com/legal/commercial-terms), leaving the Claude Code binary and its sign-in methods unmodified, and having each end user authenticate with and be billed for their own credentials. **Do not host Codegraph for other people or offer it as a service on the assumption that this local setup covers it.** Check the current terms of each provider first.

Codegraph is an independent project. It is not affiliated with, endorsed by, or approved by OpenAI or Anthropic. This section reflects the linked pages in December 2026 and is not legal advice. Provider terms can change.

## Local semantic search

By default, Codegraph finds code by meaning with **Qwen3-Embedding-0.6B**, a local model with 1,024-dimensional vectors. It runs in [Ollama](https://ollama.com/download) on your own computer and needs no account or API key. Codegraph never installs Ollama or downloads the model for you.

### Set it up

1. Install and start Ollama.
2. Download [the model](https://ollama.com/library/qwen3-embedding:0.6b) (about 640 MB):

   ```bash
   ollama pull qwen3-embedding:0.6b
   ```

3. Check that `qwen3-embedding:0.6b` is listed:

   ```bash
   curl http://127.0.0.1:11434/api/tags
   ```

4. **Ingest your repositories again.** Embeddings are created during ingestion, so a repository ingested without the model has none, even after you install it.

Codegraph always uses `http://127.0.0.1:11434`. The address is not configurable, so Ollama must listen there. Ingest again after updating the model too, because vectors from different versions are not comparable.

### Without the model

If Ollama is not running, the model is missing, or an embedding request fails, Codegraph uses lexical and graph search instead. Ingestion and questions still work. It never falls back to a paid API.

Lexical search matches words, not meaning. A question that shares no words with the code can miss it: "log out" alone does not find a function named `revoke`. Paired clients are told to send likely identifiers and synonyms in the same search, which helps only when a guess matches the code.

To choose lexical and graph search only, set `ENABLE_LOCAL_EMBEDDINGS=false` in `backend/.env`, restart the API, and ingest again. Codegraph then does not contact Ollama.

### Data and privacy

The backend sends text describing each function, and later the search queries, to Ollama on this computer. The vectors are stored in your local Neo4j, and may also be kept in the local embedding cache. Treat both as private: vectors are derived from your code and can reveal information about it. Downloading the model needs the internet; embedding does not.

This keeps only the embedding step local. A paired client still sends its provider the question and the code it reads, as described in [Privacy and shell access](#privacy-and-shell-access).

### Limitations

- Results are ranked by similarity, so they can be wrong or miss relevant code. Read the code before relying on a match.
- Only functions and methods are embedded. Constants, class attributes, and code outside functions are found by name and text.
- Embedding uses your computer's processor and memory. The first ingestion of a large repository can be much slower than without it, especially without a supported GPU.
- The model is small. Larger or hosted models may rank some queries better.

## Optional paid API mode

Paid API calls are off unless `backend/.env` contains `ENABLE_PAID_API=true`. Keys alone do nothing: a leftover `OPENAI_API_KEY` or `ANTHROPIC_API_KEY` is not used while the flag is false.

| Feature | Default (`false`) | `ENABLE_PAID_API=true` |
| --- | --- | --- |
| Search | Lexical and graph, plus semantic with the local model if available | Lexical and graph, plus semantic with OpenAI query embeddings |
| Function embeddings, during ingestion and webhook updates | Local `qwen3-embedding:0.6b`, 1,024 dimensions, or none if unavailable | OpenAI `text-embedding-3-small`, 1,536 dimensions |
| Module labels | Deterministic | `gpt-4o-mini` |
| `POST /api/chat` | Disabled; returns `503` | Claude agent billed to `ANTHROPIC_API_KEY` |

In paid API mode the local model is not used, whatever `ENABLE_LOCAL_EMBEDDINGS` says.

Restart the API after changing the flag, then ingest again: startup clears stored graphs, and embeddings and labels are created during ingestion.

### Legacy chat agent

This section applies only when `ENABLE_PAID_API=true`.

The chat endpoint invokes a repository-scoped LangGraph ReAct agent backed by `claude-sonnet-5`. The model has three tools:

| Tool | What it does |
| --- | --- |
| `search_code` | Searches stored code by name and exact text, and by meaning for queries those do not settle, with up to eight queries per call. Opens the best matches, large ones in part, and lists the locations of others. It can be limited to a file or directory. Matches in test files are not opened, only counted, or located if a query matches nothing else, unless the call includes tests or its path is a test file or directory |
| `read` | Opens whole definitions by exact name, or line ranges of files by path; up to 40 requests per call. A path without an end line opens 200 lines |
| `relations` | Lists structure without code: callers and possible callers, callees, the definitions in a file, names, file paths, external functions, and architecture modules |

Every Cypher query includes a repository predicate. The agent's tools are built per request with the validated repository name bound in code, so the model never supplies or chooses the repository scope. The system prompt tells Claude to start with `search_code`, to use `relations` for structure and architecture questions, and to describe behavior only from code it has read.

Line ranges give the agent code outside any definition, such as imports, and can cover a whole file if it fits the limit. If a name matches several definitions, the agent gets their locations and must choose one. A definition or excerpt that exceeds the remaining budget is refused in full. Smaller reads may still fit.

The [source limit](#source-limit) also applies to this agent. Each question gets at most 15 model calls. The first must use a tool, so no answer is given before looking at the repository. The last gets no tools and must answer from what was found.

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

The Vite/React interface provides a question panel beside a graph workspace, with:

- a repository input, streamed ingestion progress, client selection, companion connection, an **Open in** button that launches each question, Markdown answers, cancellation, and explicit repository deletion;
- a force-directed React Flow map with file hubs, function/external nodes, directed calls, minimap, fit/zoom controls, and a maximized graph mode;
- hover focus that dims unrelated nodes and animates adjacent edges;
- deterministic community colors, a module legend with descriptions, and multi-community filtering;
- a list under each answer of the definitions and file excerpts that were opened, linked to their source; and
- an on-demand source drawer with line numbers and syntax highlighting for every supported language.

The graph API deliberately removes `source_text`, `raw_code`, `symbols`, and `embedding` from its bulk node payload. The dashboard fetches source only when a user opens a definition or excerpt, using both the Neo4j element ID and active repository scope.

## Quick start

### Prerequisites

- Python 3.13 (the version CI tests)
- Node.js `^20.19.0` or `>=22.12.0` (required by the locked Vite toolchain)
- pnpm 11
- Docker with Docker Compose
- Codex signed in with ChatGPT, or Claude Code signed in to your own account, to ask questions
- optionally, [Ollama](https://ollama.com/download) with `qwen3-embedding:0.6b` for local semantic search
- optionally, a GitHub token for private repositories and higher GitHub API limits

No model-provider key is needed. If you turn on [paid API mode](#optional-paid-api-mode), ingestion requires an OpenAI key and `/api/chat` an Anthropic key. Keep any provider keys, the GitHub access token, and Neo4j credentials only in the backend environment; Postman requests to Codegraph must not contain them. The GitHub webhook secret also belongs in `backend/.env`, though a local webhook-signing test may need a private copy to calculate its request signature.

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

`backend/requirements.txt` pins the runtime dependencies; `backend/requirements-dev.txt` adds the test and lint tools. Use the virtual environment's `python -m pip` and `python -m pytest` so installation and test collection use the same interpreter. `backend/.env` (created in step 2) also holds the webhook secret, the optional GitHub token, and the switches for local embeddings and the paid API:

```dotenv
GITHUB_WEBHOOK_SECRET=<long random secret, also set on the GitHub webhook>
GITHUB_TOKEN=

NEO4J_URI=bolt://localhost:7687
NEO4J_USER=neo4j
NEO4J_PASSWORD=<the password from step 2>

# Semantic search with a local Ollama model. Set false for lexical and graph search only.
ENABLE_LOCAL_EMBEDDINGS=true
# Keep false unless you want Codegraph to make billed OpenAI and Anthropic calls.
ENABLE_PAID_API=false
```

For semantic search, also [install Ollama and the embedding model](#local-semantic-search) before you ingest a repository. You can skip this and add it later, but must then ingest again.

Start FastAPI **from the backend directory** so Python resolves the `app` package:

```bash
cd backend
uvicorn app.main:app --host 127.0.0.1 --port 8000 --workers 1
```

Use one worker and the loopback address. Codegraph is built for one local user, and its waiting questions and repository locks exist in only one process. Do not bind it to a public or shared network interface. Avoid `--reload` for normal use, because every restart clears the stored graphs and waiting questions.

Startup verifies Neo4j connectivity, creates the repository/property/vector indexes, waits for them to become available, clears repository-scoped data left by earlier app sessions, and then serves on `http://127.0.0.1:8000`.

### 4. Install and start the dashboard

In another terminal:

```bash
cd frontend
pnpm install --frozen-lockfile
pnpm dev
```

Open `http://localhost:5173`, enter a repository such as `psf/requests`, and select **Ingest**.

### 5. Connect a client and ask

In another terminal, from the repository root, pair one client and start its companion:

```bash
source .venv/bin/activate
cd backend
python -m app.pairing pair codex       # once; or: pair claude
python -m app.pairing connect codex    # leave running; or: connect claude
```

Choose the same client in the dashboard, enter the printed setup code, and select **Connect**. Then write a question and select **Open in Codex** or **Open in Claude Code**. See [Ask a question](#ask-a-question) for the details.

### 6. Verify the processes

```bash
curl http://localhost:8000/health
```

```json
{"status":"ok"}
```

`/health` is a process-liveness check only; it does not query Neo4j, GitHub, or a model provider. FastAPI's generated API documentation is available at `http://localhost:8000/docs`.

## Local services

| Service | Address | Purpose |
| --- | --- | --- |
| Dashboard | `http://localhost:5173` | Repository ingestion, questions, graph exploration, and source viewer |
| FastAPI | `http://localhost:8000` | API, ingestion stream, and webhook receiver |
| MCP server | `http://127.0.0.1:8000/mcp` | Tools for paired Codex and Claude Code clients |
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

### Create a question without the UI

These requests must come from the same computer. Other machines, and web pages other than the configured local dashboard, get `403`.

Check which clients are paired, whether paid API mode is on, and how code can be searched:

```bash
curl http://127.0.0.1:8000/api/handoff/status
```

```json
{"paired":{"codex":true,"claude":false},"paid_api":false,"embedding_mode":"local"}
```

`embedding_mode` is `local` if the local embedding model is available, `openai` in paid API mode, or `lexical` if search has only names, text, and the graph. It describes the server now, not a repository: one ingested without embeddings must be ingested again to be found by meaning.

To launch questions through a companion, start `python -m app.pairing connect codex` and exchange its setup code for a launch token. The code works once and expires after five minutes, so this takes the place of entering it in the dashboard:

```bash
curl -X POST http://127.0.0.1:8000/api/handoff/connect \
  -H 'Content-Type: application/json' \
  -d '{"client":"codex","code":"<setup code>"}'
```

The response is `{"launch_token":"..."}`, returned only this once. Create the question with it, and the companion opens the client:

```bash
curl -X POST http://127.0.0.1:8000/api/handoff \
  -H 'Content-Type: application/json' \
  -d '{"client":"codex","repo_name":"psf/requests","message":"Which functions call send, and where are they defined?","launch_token":"<launch_token>"}'
```

The response contains `question_id`, `poll_token`, and `expires_in` in seconds. Treat `launch_token` and `poll_token` as secrets, and keep them out of prompts. Then poll:

```bash
curl -X POST http://127.0.0.1:8000/api/handoff/poll \
  -H 'Content-Type: application/json' \
  -d '{"question_id":"<question_id>","poll_token":"<poll_token>"}'
```

The result is `{"status":"pending"}`, or an object with `"status":"answered"`, `response`, and `source`. A `409` means that the question failed, for example because the client exited without answering; its `detail` says why, and it should not be retried. To cancel, send the same body to `/api/handoff/cancel`.

Without `launch_token`, this is a [manual question](#manual-questions-api-only) and nothing is started. In a client opened with `python -m app.pairing run codex`, ask it to call `get_question` with the `question_id` and finish with `submit_answer`.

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
| `GET` | `/api/handoff/status` | Report which clients are paired, whether paid API mode is on, and the `embedding_mode` |
| `POST` | `/api/handoff/connect` | Exchange a companion's `code` for `client` for a `launch_token` |
| `POST` | `/api/handoff` | Create a question from `client`, `repo_name`, and `message`, and launch it if `launch_token` is given; returns `question_id`, `poll_token`, and `expires_in` |
| `POST` | `/api/handoff/poll` | Return `pending`, or the submitted answer and its sources, for a `question_id` and `poll_token`; `409` if the question failed |
| `POST` | `/api/handoff/cancel` | Cancel the question for a `question_id` and `poll_token` |
| `POST` | `/api/handoff/companion/start`, `/tick`, `/stop` | Used by the companion with the client's pairing token as a bearer token; not meant for other callers |
| MCP | `/mcp` | Question, search, read, relations, and answer tools for paired clients |
| `POST` | `/api/chat` | Legacy in-process agent; returns `503` unless `ENABLE_PAID_API=true` |
| `DELETE` | `/api/repositories/{repo_name}` | Delete all graph data in one normalized repository scope |
| `DELETE` | `/api/repo` | JSON-body cleanup endpoint used by browser unload keepalive requests |
| `POST` | `/api/webhooks/github` | Verify and acknowledge a GitHub event for background processing |

Request models enforce nonblank inputs, a 10,000-character limit on questions, canonical `owner/repository` identifiers, and HTTPS GitHub repository URLs.

Both forms of the code endpoint return `code`, `file_path`, and `name`. Line numbers are 1-based and inclusive, and must be given together; a missing bound, a number below 1, or an end before the start returns `422`. Lines are separated by `\n` alone, and the last one is returned without its newline. An excerpt returns `404` if the file is unknown, belongs to another repository, has no stored source, or lacks any requested line. A line range works only with a `File` ID, and a `File` ID only with a line range; other combinations return `404`. The endpoint reads the current graph, so after a webhook update an earlier range can return different lines.

## GitHub webhook path

Configure GitHub to send JSON events to:

```text
https://your-host.example/api/webhooks/github
```

The endpoint requires GitHub's `X-Hub-Signature-256` HMAC header and compares it in constant time against `GITHUB_WEBHOOK_SECRET`. Bodies that are not JSON objects receive HTTP `400`. The route parses `push` payloads into a validated change set before responding: a processable push is acknowledged with HTTP `202` and `"status": "accepted"`, then applied in a FastAPI background task. Other signed events, incomplete pushes, and pushes without supported source changes are also acknowledged with `202` (so GitHub does not retry them), but with `"status": "ignored"` and a `reason`.

For each accepted push, the backend fetches added and modified source files at the immutable `after` SHA. If a fetch or parse fails, the update stops before graph writes and the backend logs the error. A successful update removes deleted files and stale definitions, writes the changed files' source, functions, constants, and class attributes, rebuilds outgoing calls from changed files, and refreshes communities if the call graph changed. Webhook updates follow `ENABLE_PAID_API` too: by default they use the local model for embeddings, or none if it is unavailable, and request no LLM labels.

Webhook updates keep the token baseline from the last full ingestion. They reuse current community labels when the affected files have the same function IDs, qualified names, and call targets, as after an edit to constants alone. A full ingestion reconciles calls from unchanged files to new or renamed definitions. Webhook deliveries are processed without deduplication.

## Correctness and reliability boundaries

| Mechanism | Implemented behavior | Boundary |
| --- | --- | --- |
| Repository isolation | Scope predicates are present in graph writes, reads, tools, source lookup, and deletion; tests exercise cross-repository separation. | Codegraph is for one local user. Pairing covers the MCP server; the handoff routes also refuse other machines and origins. There is no user/tenant authentication on the dashboard API. |
| Archive handling | Every zip member is resolved beneath the temporary extraction root before extraction. | Archive size and repository size are not limited by application configuration. |
| Database initialization | Required property and cosine vector indexes (1,024 dimensions for local embeddings, 1,536 for OpenAI) are created with `IF NOT EXISTS`; the vector index is filterable by repository, so semantic search only ranks the requested one, and awaited once per process. | The API fails startup if Neo4j remains unreachable. |
| Bounded writes | Files, functions, variables, and calls are committed in batches of 512. | A full replacement spans multiple transactions and can be partially applied. |
| Parser failures | A full ingestion stops before writing anything if a supported file cannot be read or parsed. | Files with syntax errors still parse, with whatever Tree-sitter could recover. |
| Overlapping updates | Rebuilds, webhook updates and deletions of one repository run one at a time; different repositories run in parallel. | The lock covers one API process, and orders graph writes rather than downloads, so close-together pushes can still be applied out of order. |
| GDS cleanup | Temporary projections are dropped in a `finally` block, including algorithm/projection-consumption failures. | GDS or labeling failure fails the overall ingestion after graph records may already exist. |
| Source minimization | The bulk graph leaves out `source_text`, `raw_code`, `symbols`, and `embedding`; source requires a separate scoped lookup. Question tools open definitions and file excerpts only up to a limit per question. | The unauthenticated source endpoint still exposes stored code to any caller that can reach it. |
| Webhook authenticity | HMAC SHA-256 signatures use `hmac.compare_digest`. | There is no replay cache, delivery-ID deduplication, queue, retry store, or webhook audit table. |

## Testing

### Backend

```bash
cd backend
python -m pytest --collect-only -q
python -m pytest -q
ruff check .
```

Run these with the virtual environment activated. The backend suite combines mocked unit/API tests with live-Neo4j integration cases. pytest does not read `backend/.env`, and it overrides the provider keys with empty values. To run the live database tests, set `NEO4J_URI`, `NEO4J_USER`, and `NEO4J_PASSWORD` explicitly in the environment, pointing at a disposable database; otherwise they skip themselves. Set `REQUIRE_LIVE_NEO4J=1` to make every skip a failure, as CI (`.github/workflows/ci.yml`) does; only tests marked `staged_app`, which run the macOS app's own Neo4j and llama-server, may still skip when `CODEGRAPH_TEST_RESOURCES` or `CODEGRAPH_LLAMA_RESOURCES` is unset. Never point them at a database you want to keep: starting the API against one deletes every repository graph in it. A missing Python import during collection means the active interpreter has not installed all of `backend/requirements-dev.txt`—it is not an expected test skip.

Key validated behaviors include:

- parser coverage across all supported extensions and exact function-source capture;
- file-level failure isolation, concurrent progress reporting, and token-baseline accounting;
- repository-scoped graph writes, reads, source lookup, agent tools, and deletion;
- one transaction per persistence micro-batch for large inputs;
- paid-mode embedding batching/order validation and community structured output;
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
| `ENABLE_LOCAL_EMBEDDINGS` | Local semantic search | `true` | Uses `qwen3-embedding:0.6b` from Ollama at `127.0.0.1:11434` if available. Set `false` for lexical and graph search only. Has no effect in paid API mode. |
| `ENABLE_PAID_API` | Paid API mode | `false` | Only `true` allows billed OpenAI and Anthropic calls. Keys are ignored while it is false. |
| `ANTHROPIC_API_KEY` | `/api/chat` in paid API mode | empty | The active model is currently hard-coded to `claude-sonnet-5`. |
| `OPENAI_API_KEY` | Embeddings and LLM labels in paid API mode | empty | Used by `text-embedding-3-small` and `gpt-4o-mini`. |
| `CORS_ORIGINS` | Browser access from the dashboard | `["http://localhost:3000","http://localhost:5173"]` | JSON list of allowed dashboard origins. |

The frontend reads its API base from `VITE_API_BASE` (see `frontend/.env.example`), defaulting to `http://localhost:8000`. During development, Vite proxies only the `/api/repo` cleanup request sent when the page closes. The dashboard contacts the backend directly for handoff requests. A dashboard served from another local origin must also be listed in the backend's `CORS_ORIGINS`.

## Repository structure

```text
Codegraph/
├── backend/
│   ├── app/
│   │   ├── agent/          # LangGraph tools, agent orchestration, and its graph queries
│   │   ├── communities/    # Leiden clustering, community storage, and labeling
│   │   ├── database/       # Shared Neo4j driver and error mapping
│   │   ├── embeddings/     # Embedding model constants, generation, and local cache
│   │   ├── graph/          # Neo4j schema, graph writes and reads, dashboard graph view
│   │   ├── handoff/        # Questions for paired clients: routes, MCP server, and local-only checks
│   │   ├── ingestion/      # GitHub download, source discovery, call resolution, graph ingestion, progress
│   │   ├── parsing/        # Language registry, tree-sitter parser, file symbols, and function identity
│   │   ├── repositories/   # Validated GitHub repository names and URLs
│   │   ├── webhooks/       # GitHub webhook route, signature check, push events, and pipeline
│   │   ├── config.py       # Backend settings
│   │   ├── paid_api.py     # Switch that keeps paid model providers off by default
│   │   ├── pairing.py      # Commands to pair, connect, run, and revoke a native client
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
│   │   │   ├── chat/       # Question panel, messages, composer, and answers
│   │   │   ├── code/       # Source drawer
│   │   │   ├── graph/      # Graph canvas, legend, layout, highlighting, and community colors
│   │   │   └── repository/ # Repository form and ingestion state
│   │   ├── shared/         # Backend client, API base resolution, and icons
│   │   ├── App.jsx         # Dashboard shell wiring the features together
│   │   └── main.jsx        # React entrypoint
│   ├── package.json
│   └── pnpm-lock.yaml
├── desktop/                # macOS app: Swift shell and build scripts
└── docker-compose.yml      # Local Neo4j + GDS service
```

The `backend/` and `frontend/` directories form the full application.

## Security and data handling

- The ingestion URL validator restricts downloads to HTTPS GitHub repository URLs, and archive extraction rejects paths outside its temporary directory.
- GitHub webhook payloads are authenticated with a shared HMAC secret. The MCP server accepts only paired clients, and it and the handoff routes answer only requests from this computer. Other API routes have **no user authentication or authorization**, so keep the API on `127.0.0.1`.
- Private-repository source can be downloaded with `GITHUB_TOKEN`, stored in Neo4j as `raw_code` and as whole files in `source_text`, and returned through the source endpoint. Do not expose this API publicly without an access-control layer.
- In the default mode the backend sends nothing to OpenAI or Anthropic. Embeddings are computed by Ollama on this computer. The native client sends its provider the question and all tool results, which can include any stored source code. See [Privacy and shell access](#privacy-and-shell-access).
- With `ENABLE_PAID_API=true`, OpenAI also receives function names/file paths for embeddings and community labeling, and search queries. Anthropic receives `/api/chat` questions plus the tool outputs selected during the agent run. Review provider policies before ingesting sensitive repositories.
- Compose publishes Neo4j Browser and Bolt on all host network interfaces, protected only by the password from `backend/.env`. Use a strong password and a firewall on shared networks, and treat the Compose file as local-only.
- CORS permits the configured localhost dashboard origins; CORS is a browser policy, not an authorization boundary.
