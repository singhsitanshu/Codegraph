# CodeGraph for macOS

CodeGraph.app puts the dashboard, the API, the graph database, and a local embedding model in one Mac app. **Using the built app needs no Docker, Ollama, Python, Node, or Java.** To ask questions, you also need your own Codex or Claude Code, installed and signed in.

You build the app yourself, for use on your own Mac. There is no download, and the build [must not be redistributed as it is](#signing-and-redistribution).

**Requirements:** an Apple Silicon Mac (arm64) with macOS 14 or later. Intel Macs are not supported.

## Build

You need these to build the app, but not to run it:

- Xcode or its command line tools, with Swift 6 (`xcode-select --install`)
- Python 3.13 for Apple Silicon from [python.org](https://www.python.org/downloads/macos/); conda Python is refused
- Node.js `^20.19.0` or `>=22.12.0`, and pnpm 11
- an internet connection and several gigabytes of free disk space

Quit CodeGraph if it is running, then run from the repository root:

```bash
(cd frontend && pnpm install --frozen-lockfile)
bash desktop/build-app.sh
```

The result is `desktop/dist/CodeGraph.app`, which is more than 1 GB. Move it to Applications if you like, then open it:

```bash
open desktop/dist/CodeGraph.app
```

If Python 3.13 is not in the python.org location, name it with `CODEGRAPH_PYTHON=/path/to/python3.13`.

The first build downloads Neo4j, a Java runtime, llama.cpp, and the embedding model, and checks each against a pinned SHA-256. Later builds reuse these files from `desktop/build/downloads`, but still need the internet for Python packages and token encodings. The build does not use your shell's variables or copy any `.env` file. Rebuilding keeps your [saved data](#your-data).

## Use

1. **Open CodeGraph.** The first start can take a minute. The app needs port `48737` and starts everything else itself.
2. **Ingest a repository.** Enter a public GitHub repository, such as `psf/requests`, and select **Ingest**. It then stays listed under **On this Mac**, so you can open it again without ingesting. Ingest it again to pick up new commits.
3. **Ask a question** with Codex or Claude Code, as described below.

Closing the window quits the app and stops its database and model.

### Ask with Codex or Claude Code

Install [Codex](https://developers.openai.com/codex/) or [Claude Code](https://code.claude.com/docs/en/overview) first, and sign in once in Terminal with your own plan: `codex login` or `claude auth login`. The app does not include either one, and never asks for your sign-in.

There is nothing to connect. CodeGraph checks by itself whether each client is installed and signed in. Choose one, write a question, and send it. CodeGraph then starts the client for that question:

| Client | How it runs |
| --- | --- |
| **Codex** | In the background. It cannot ask you for permission |
| **Claude Code** | In a terminal inside the CodeGraph window. It is your own, unmodified Claude Code. It uses CodeGraph's tools without asking, and you answer anything else it asks there |

The answer appears in the dashboard either way. You need no setup code, no copied command or prompt, and no separate Terminal window. CodeGraph adds no MCP server to the client's settings.

### Approvals and billing

- **Claude Code uses CodeGraph's tools without asking you.** For each question, CodeGraph starts it with permission for exactly five tools: `get_question`, `search_code`, `read`, `relations`, and `submit_answer`. They work only for that question and its repository. This is an option of Claude Code for that one session, and CodeGraph does not change your Claude Code settings.
- **Claude Code can still ask about other things.** It may ask whether you trust its workspace folder the first time, or show a prompt that your organization's managed settings require. CodeGraph never answers these for you. Answer them in the terminal, and refuse anything you do not expect.
- **Codex cannot ask for permission.** It runs in the background with no prompts to answer, so send it only questions you are happy to have answered unattended. Choose Claude Code to watch the work in its terminal.
- **Each client has limits, not a sandbox by CodeGraph.** It starts with fewer tools, but that relies on its own options and is not a sandbox enforced by CodeGraph.
- **Questions use your account with OpenAI or Anthropic.** Plan limits and charges apply. If the client is signed in with an API key, or has one saved, questions may be billed at API rates. Check with `codex login status` or `claude auth status`.
- **The client sends its provider your question and the source code it reads.** Check your account's data settings before asking about sensitive code.

See [Limits and billing](../README.md#limits-and-billing) and [Privacy and shell access](../README.md#privacy-and-shell-access) for more.

## Local model and paid APIs

Three kinds of model can be involved. Only the first is part of the app:

| Model | Used for | Where it runs | Cost |
| --- | --- | --- | --- |
| Qwen3-Embedding-0.6B, Q8 | Finding code by meaning | On this Mac, in the bundled llama.cpp with Metal | None |
| The model your client uses | Answering questions | OpenAI or Anthropic | Your plan or API billing |
| Paid API mode | OpenAI embeddings, LLM labels, legacy chat | OpenAI and Anthropic | Your API keys |

The embedding model turns functions and search queries into vectors. **It does not write answers.**

Paid API mode is always off in the app and has no setting there. It is an explicit opt-in of [developer mode](../README.md#optional-paid-api-mode). This does not make your client's usage free.

If the embedding model stops while the app is open, search continues with names, text, and the graph. Restart the app to bring the model back. Ingest again any repository that you ingested in the meantime.

## What works offline

| Works offline | Needs the internet |
| --- | --- |
| Opening the app and saved repositories | Ingesting a repository, which downloads it from GitHub |
| Browsing the graph, modules, and stored source | Asking questions, because the client calls its provider |
| Computing embeddings | Signing in to a client |

The app has no GitHub token setting. It can therefore ingest **only public repositories**, within GitHub's lower limits for requests without a token. GitHub webhooks do not work with it either. Use developer mode for private repositories and webhooks.

## Your data

| Location | Contents |
| --- | --- |
| `~/Library/Application Support/CodeGraph/v1` | Graphs, stored source code, embeddings, and the database's logs and password |
| `~/Library/Logs/CodeGraph` | Logs of the current and previous start |
| `~/.config/codegraph` | Pairing tokens from developer mode or an earlier version of the app, and the clients' workspace |

- **Repositories are kept** when you quit, restart, or rebuild the app. They stay until you select **Delete** in the dashboard or ingest them again, which replaces them.
- **Deleting a repository is not secure erasure.** Its vectors can remain in the embedding cache, and parts of its data in the database's files until they are overwritten.
- **Questions and answers are not kept.** They disappear when you quit or reload. Your client and its provider may keep their own history.
- The files are private to your macOS account but not encrypted by CodeGraph. Turn on FileVault to protect them on disk, and remember that backups may include them.

### Remove everything

1. **If you connected a client with an earlier version of the app, revoke it first.** That version added a `codegraph` MCP server to the client's settings, and the command that removes it is inside the app. Use the path where you keep the app:

   ```bash
   /Applications/CodeGraph.app/Contents/Resources/backend/codegraph-backend pairing revoke codex
   /Applications/CodeGraph.app/Contents/Resources/backend/codegraph-backend pairing revoke claude
   ```

   Developer mode uses the same pairing, so this also disconnects a client from it.
2. Quit CodeGraph, then delete the app and the first two folders above.
3. Delete `~/.config/codegraph` too if you do not use developer mode.

## Security

- The server listens only on `127.0.0.1`. The dashboard and API accept only the app's window, using a new secret for each start. The app sends it only after its server holds the port, so another program cannot collect it there. A browser, curl, or Postman cannot use the dashboard or API. The clients use their own token and cannot reach the dashboard or the rest of the API.
- This does not protect against other software running under your macOS account, which can read the same files as you.
- Ingested code is parsed, never run. It is still untrusted and may contain text written to steer an agent, and neither client asks before it uses CodeGraph's tools on it. Read anything else that Claude Code asks carefully.
- The app does not update itself. Pull the latest source and rebuild to get fixes.

## Differences from developer mode

[Developer mode](../README.md#quick-start) runs each part from source and is the one to use for changing CodeGraph.

| | CodeGraph.app | Developer mode |
| --- | --- | --- |
| Platform | macOS 14 or later, Apple Silicon | Wherever the tools run; pairing needs macOS or Linux |
| Database | Bundled Neo4j and Java | Neo4j in Docker |
| Embeddings | Bundled model in llama.cpp | The same model in your own Ollama, optional |
| Dashboard | App window | Browser, `http://localhost:5173` |
| Address for clients | `http://127.0.0.1:48737/mcp` | `http://127.0.0.1:8000/mcp` |
| Client setup | None; an installed, signed-in client is found | `python -m app.pairing` and a setup code |
| Codex runs | In the background | In your terminal |
| Claude Code runs | In a terminal inside the app | In your terminal |
| Repositories | Kept until deleted | Cleared at each API start and when the page closes |
| Settings | [Source token ceiling](../README.md#source-limit) from the launch environment | `backend/.env` |
| Private repositories, webhooks, paid API mode | Not available | Available |
| Direct API access | Blocked | From this computer |

The two keep separate graphs. Pairing a client is needed only in developer mode.

## Troubleshooting

- **The app does not start:** select **Show Logs**, on the error screen or in the **Help** menu. The database's own log is `neo4j/logs/console.log` in the [data folder](#your-data). If port `48737` is in use, quit the other program, or wait a moment if you just closed CodeGraph.
- **A client is shown as not installed or not signed in:** check that `codex login status` or `claude auth status` works in a new Terminal window. Sign in there if needed.
- **A client works in Terminal but not in the app:** the app does not read your shell's settings. A client installed in an unusual place, or a `PATH`, `CODEX_HOME`, or `CLAUDE_CONFIG_DIR` set only in a file such as `~/.zshrc`, can therefore make the app miss the client or see a different sign-in. Use the client's standard install and settings locations.
- **Claude Code does not answer:** check its terminal inside CodeGraph, where it may be asking whether you trust its folder, or waiting for another answer from you.

## Signing and redistribution

The build is signed ad hoc and not notarized by Apple. That is enough on the Mac that built it. A copy sent to another Mac may be blocked by Gatekeeper.

**Do not give the built app to anyone else.** Signing is not the only obstacle:

- **Neo4j Graph Data Science:** the bundled prebuilt jar contains an agreement that forbids distribution, although its notice names the GPL-3.0. Settle this with Neo4j first.
- **Other bundled programs:** Neo4j Community (GPL-3.0), the Temurin Java runtime (GPL-2.0 with the Classpath Exception), llama.cpp, and the Qwen model (Apache-2.0) each set their own conditions. So do the Python and JavaScript packages, whose licenses the build does not collect.
- **CodeGraph itself:** this repository has no license file, so it grants no general right to redistribute it.

The bundled notices are in `Contents/Resources`, in `neo4j/BUNDLED_SOFTWARE.txt`, `llama/LICENSES.txt`, `models/NOTICE.txt`, and `jre/NOTICE`. This section is not legal advice.
