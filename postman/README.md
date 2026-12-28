# CodeGraph API in Postman

This directory contains one Postman Collection v2.1 JSON file for the **active** `backend/app` FastAPI service and a secret-free local environment example. The `01 - Repository Workflow` folder is an automated API lifecycle check, not a replacement for backend pytest or frontend Node tests. The root-level prototype API is intentionally excluded.

## Start the application

Follow the [project quick start](../README.md#quick-start): start Docker/Neo4j with GDS, install the packages from `backend/requirements.txt`, configure `backend/.env`, and start FastAPI **from `backend/`** with `uvicorn app.main:app --host 127.0.0.1 --port 8000 --workers 1`. `GET http://localhost:8000/health` should return `{"status":"ok"}`. The React frontend is optional when exercising the API through Postman.

## Import and select

1. In Postman, import `collections/codegraph-api.postman_collection.json`.
2. Import `environments/codegraph-local.example.postman_environment.json`.
3. Select **CodeGraph Local (example)** as the active environment.
4. Review `repository_url`. The example points to [`pallets/itsdangerous`](https://github.com/pallets/itsdangerous), a small public Python repository with several functions; Python is a supported parser language. You may substitute another small public or backend-token-accessible HTTPS GitHub repository. Keep `base_url` at `http://localhost:8000` for the default local API.
5. In Collection Runner, select only **01 - Repository Workflow**, keep the request order, set **one iteration**, and run serially. Do not run simultaneous instances against the same repository scope.

The workflow automatically chains seven requests:

1. Health confirms process liveness and clears dynamic values from an interrupted prior run.
2. Ingestion parses each NDJSON line, rejects error records even when HTTP is `200`, and captures the API-returned canonical `repo_name`.
3. Graph checks for nodes, excludes bulk source and embedding vectors, then captures an internal Function's ID and name and a File's ID and path.
4. Source fetches that Function's code through the repository-scoped endpoint.
5. File excerpt reads line 1 of that File through the same endpoint with `start_line` and `end_line`.
6. Path-based delete permanently removes the selected repository graph.
7. Cleanup reads the graph again, requires empty `nodes` and `edges`, then clears the captured values.

The workflow mutates Neo4j and calls GitHub. With the default `ENABLE_PAID_API=false` it makes no model-provider calls; with `true`, ingestion makes billed OpenAI calls. Use a local instance with valid backend configuration. A failed ingestion can leave a partially rebuilt scope. Collection Runner may continue to later requests after an assertion fails, so inspect the run report; if cleanup did not succeed, remove the scope manually. Run the folder, not the entire collection. `00 - Health` is a standalone liveness request. The path-based delete in the workflow is the preferred normal cleanup mechanism.

## Focused failure cases

`02 - Validation and Failure Cases` covers insecure and non-GitHub ingestion URLs, a malformed repository scope, unknown function source (`404`), an incomplete source line range (`422`), streamed ingestion failure, and repeated deletion. The invalid URLs and malformed graph request fail before external services. The nonexistent-repository ingestion case does contact GitHub; its expected `200` NDJSON stream must contain an `error` record and no successful `progress: 100` record. This is an intentional demonstration that HTTP success does not imply ingestion success.

The two delete requests must run consecutively. The first generates a unique synthetic `postman-validation/delete-…` scope and the second deletes that same scope again, asserting the API's existing `200` success response both times. They require Neo4j but do not use `active_repo_name`; the temporary variable is cleared after the second success. You can run the first eight requests in this folder in order, or send individual cases. Exclude **Browser-lifecycle cleanup (compatibility; manual only)** from a folder run: it is a separate destructive frontend-compatibility request that uses `active_repo_name`.

## GitHub webhook HMAC checks

In your selected **private** local Postman environment, set `webhook_secret` to the same value as `GITHUB_WEBHOOK_SECRET` in `backend/.env`. The committed example leaves it empty; never commit or share a populated environment export. Run the six requests in `03 - GitHub Webhook` individually or in order. Use a Postman runtime with [Web Crypto support](https://learning.postman.com/docs/tests-and-scripts/write-scripts/postman-sandbox-reference/pm-require).

The folder's pre-request script writes each case's literal payload to `webhook_raw_body`, resolves the exact raw request body that Postman will transmit, signs its UTF-8 bytes with HMAC-SHA256, and sets `webhook_signature` to `sha256=<lowercase hex digest>`. The valid case sends a JSON object with `X-GitHub-Event: ping`; it has no repository or commit data and exercises authentication without a meaningful graph update. The negative cases omit the signature header, alter a valid digest, sign body A while transmitting different body B, or correctly sign malformed/non-object JSON. Do not prettify, re-serialize, or otherwise change a signed raw body after signing: any byte change invalidates its HMAC.

`202 Accepted` confirms that the webhook passed request validation and was scheduled for in-process background processing. It does **not** prove that background graph processing completed successfully. The API exposes no durable webhook job ID or completion endpoint, so this collection has no sleep or polling step.

## Native client handoff

`04 - Native Client Handoff` exercises the dashboard's question flow. You run the companion and send each request yourself, so do not include this folder in a folder run.

1. From `backend/`, with the virtual environment activated, run `python -m app.pairing pair codex` once, then `python -m app.pairing connect codex`, and leave it running. Each client can have only one companion, so stop one that the dashboard already uses. Use `claude` in both commands for Claude Code, and set the collection variable `handoff_client` to match.
2. In `01 - Repository Workflow`, send only **Check API health** and **Ingest GitHub repository**. This sets `active_repo_name` and leaves the graph in place.
3. Send **Handoff status** and confirm that your client is paired.
4. Put the setup code that `connect` printed in the current value of `handoff_setup_code`, and send **Connect companion**. It stores `handoff_launch_token` and clears the code, which works only once and expires after five minutes.
5. Send **Launch question**. It stores `handoff_question_id` and `handoff_poll_token`, but does not open the client yet.
6. Within 30 seconds, send **Poll question** once. This first poll returns `pending` and allows the companion to open the client in its terminal; answer the client's permission prompts there. Without it the question expires, a later poll returns `404`, and you can launch again.
7. Send **Poll question** again until `status` is `answered`. A `409` means that the question failed, for example because the client exited without answering; do not retry it. To test cancellation instead, send **Cancel question** while it is pending, and check that the client session closes.
8. Send **Delete repository graph (preferred)** from the workflow to clean up.

The API also accepts manual questions, which the dashboard never creates. To test one, use `run` instead of `connect`, skip **Connect companion**, and send **Create manual question (API only)**. Then ask the client to call `get_question` with that question ID and finish with `submit_answer`. Do not give it the poll token.

The client's work counts against your own provider plan or billing, and the source it reads is sent to that provider. The MCP endpoint `http://127.0.0.1:8000/mcp` and the `/api/handoff/companion/` routes need the client's pairing token, so they are not part of this collection. Never copy that token into Postman.

## Legacy paid API

`05 - Legacy Paid API (opt-in)` contains the `/api/chat` requests. They work only when the backend runs with `ENABLE_PAID_API=true`; otherwise this endpoint returns `503`, even if keys are set. **Ask Graph-RAG question** makes billed Anthropic calls and may call OpenAI. It needs `active_repo_name`, so ingest first as in the handoff steps. It checks for a nonempty answer, verifies the kind and line range of each entry in `source.definitions`, and checks that source tokens add up and stay within the limit.

## Configuration and secret boundary

Postman sends requests only to CodeGraph's public HTTP API. Provider sign-ins stay inside Codex or Claude Code. Optional OpenAI and Anthropic keys, Neo4j credentials, and any GitHub access token stay in the ignored `backend/.env` file; they are not collection or Postman environment variables. The webhook-signing test is the sole exception for backend secrets: it needs a **private local copy** of `GITHUB_WEBHOOK_SECRET` in Postman's `webhook_secret` environment variable. The committed example environment contains no secrets. `handoff_setup_code`, `handoff_launch_token`, and `handoff_poll_token` are short-lived secrets held in collection variables; clear them before you export or share the collection.

The collection uses the Postman [Collection v2.1 format](https://schema.getpostman.com/json/collection/v2.1.0/collection.json), which Postman can [import as native data](https://learning.postman.com/docs/getting-started/importing-and-exporting/importing-data). No Postman CLI, monitor, or mock server is required for this ticket.
