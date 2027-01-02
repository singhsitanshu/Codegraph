# Held-out CodeGraph validation

This suite tests repository investigation when a name search is noisy or static edges miss part of a path. It uses two generated Python repositories and three matched conversations per repository, each with an initial question and two follow-ups.

| Conversation | Hard fixture | Paired control |
|---|---|---|
| Receipt impact | A common `record` name, 320 occurrences in unrelated station modules, a renamed import, and an unrelated audit write | A distinctive writer name and ordinary import, with the same distractors, callers, and behavior |
| Manifest callback | A callable is rebound locally, passed on its own line, stored in a queue, and called later | The same callable is passed directly, with identical queue, dry-run, and drain behavior |
| Depot flow | A multi-hop path selects an aliased handler out of a dispatch table | The same path selects its handler with explicit branches and function calls |

The conversation instructions are identical on both variants. Each case also asks about an absent effect or path. The fixture oracle runs both repositories under Python and checks call traces, output, state changes, and absence of writes on guarded paths. It has no dependency on CodeGraph or any search tool. The answer rubric was authored from the source and executable checks. It stays in [rubric.json](rubric.json), separate from [prompts.json](prompts.json) and from both generated repositories.

## Run locally

From the checkout root, use Python 3.13. Preparing repositories, rendering prompts, and scoring require only the standard library. The retrieval probes also require the backend dependencies, `rg`, and staged CodeGraph resources with the bundled `neo4j` and `jre` directories. See the desktop staging scripts if those resources are missing.

```sh
heldout_parent="$(mktemp -d)"
heldout_run="$heldout_parent/run"
python backend/benchmarks/heldout/run.py prepare "$heldout_run" --seed 61917 --repeats 2
PYTHONPATH=backend python backend/benchmarks/heldout/run.py probe "$heldout_run" \
  --resources /path/to/CodeGraph.app/Contents/Resources --seed 61917 --repeats 3
python -m unittest discover -s backend/benchmarks/heldout
```

The probe starts a fresh local Neo4j with a temporary data directory, ingests both repositories through the application, runs the public CodeGraph search and relations tools, and stops Neo4j. Paid APIs, local embeddings, and LangSmith tracing are disabled for the probes. ripgrep gets the same identifier and scope as its corresponding CodeGraph call. The relation probes compare a structure lookup to literal matches for the same name. Each block uses fresh CodeGraph source accounting and shuffles the arm order. Ingestion time is recorded separately.

`operator/probes.json` records fixture digests, checkout provenance, per-probe timing, result bytes, calls, target and other file mentions, and whether an exact-search response contained the standalone callback argument. It contains metrics only. CodeGraph can mention a file in a related-result note without showing source, so file mentions measure discovery. The standalone argument metric checks the actual returned text.

## Run a model comparison when provider access is authorized

Preparation writes `operator/plan.json` with a seeded order of case, variant, repeat and arm. At two repeats it schedules 36 conversations and 108 turns. The probe runs independently of that schedule. Use one worker on an awake machine and the same pinned Claude Code version, explicit model ID, effort, timeout and repository bytes across all arms. Record those settings and the exact runtime revision with your local results. Use a fresh isolated profile without extensions, extra MCP servers, web access or write access to the subject repositories. Give every answering process only its assigned repository and turn prompt. Keep the alternate fixture, harness, plan, oracle, rubric and all other answers outside the answering process's filesystem view.

- **CodeGraph** uses the real desktop handoff backed by a private index of the assigned fixture. Use the local ingestion entry point, `backend/ingest_local_repo.py`, against the same Neo4j the handoff serves and submit the prompt through the desktop. Pin the launched Claude client to the chosen model and effort and verify the settings from the session. Record whether local embeddings loaded, the fixture ingestion time and any missing telemetry. Keep the graph's build and client restrictions intact.
- **Plain** runs Claude Code in the assigned checkout with its default built-in tool descriptions. Allow repository inspection through Read, Grep, Glob and read-only Bash while blocking edits, external tools and network access to the shell. Keep access to the chosen model available to Claude itself.
- **Minimal** uses the same plain profile and permission policy with only Read, Grep, Glob and Bash in the tool catalog. With Claude Code 2.1.352 the catalog selector is `--tools 'Read,Grep,Glob,Bash'`. Capture the plain and minimal arms in print mode with JSON output, using the same explicit `--model`, `--effort`, `--strict-mcp-config`, `--no-chrome`, and `--no-session-persistence` settings. CLI allowlists alone do not restrict the shell's filesystem or network.

The desktop launches a client per question on the pinned base. For an equal follow-up test, start a fresh client on every turn in all three arms and replay just that arm's earlier user messages and answers. This measures follow-up reasoning with visible chat history. A native persistent-session comparison needs its own experiment and protocol.

Run one conversation at a time in plan order. Render each turn on the operator side, save only the rendered prompt for the answering client, and record the answer before rendering the next turn.

```sh
python backend/benchmarks/heldout/run.py prompt "$heldout_run" run-0001 1
```

Append one object per scheduled turn to `operator/answers.jsonl`. Use `ok`, `error`, `timeout`, or `unrun`; omit the answer for failed or skipped turns. Mark later turns `unrun` if a prior turn fails. Keep failures in the run rather than retrying just the losing arm. If you need to retry because of a machine interruption, document it and rerun the entire matched block in a separately identified experiment.

```json
{"run":"run-0001","turn":1,"status":"ok","answer":"An illustrative answer with freight/receipt.py:1.","metrics":{"seconds":9.3,"tool_calls":2,"requests":3}}
```

Start wall time at submission, end it at the final answer or failure, and exclude ingestion. Metrics are optional. Record `requests` as provider requests, `tool_calls` as tool invocations, `input_tokens` as uncached input, `cache_read_tokens` and `cache_write_tokens` separately, and `output_tokens` as reported by the same source in each arm. Use per-turn increments when the collector provides session totals. Record `cost_usd` using one pricing revision and accounting convention across arms. Leave missing values absent or null, and record a genuine measured zero as zero.

## Grade in a separate session

```sh
python backend/benchmarks/heldout/run.py blind "$heldout_run"
```

Give an independent grader only `blind/packet.json` and the matching source snapshot for each packet group. The packet has shuffled opaque conversation IDs, the question, all turns in order, the answer text, and the prewritten rubric. It omits arm, repetition, usage, run IDs, and failure details. A null answer has no grade. Keep the operator's map private until grading is locked. Keep answer text verbatim so the grader can see hedging and wrong claims. Tool-specific wording can still reveal an arm.

For each successful turn, check the answer against its list of facts and the fixture source. Give each fact `1` for complete and correct, `0.5` for substantially correct but incomplete and `0` for missing or incorrect. Treat a claim asserted without adequate evidence as incomplete even if its conclusion happens to be right. Count distinct wrong claims once per turn. A major wrong claim changes the identified target, a caller, a route, a side effect, or a conclusion about absent behavior. Count major claims within the wrong total. Score usefulness from 1 to 10. Use 3 for a mostly unusable answer, 5 for partial investigation, 7 for usable with material gaps, 9 for complete and actionable, and 10 for complete, well-cited, concise and explicit about relevant uncertainty. Apply the same anchors across the shuffled conversations. A second independent grader can score the same packet before comparing judgments.

Write one JSON object per successful turn in `blind/grades.jsonl`, with the facts in rubric order. The example values below illustrate the format.

```json
{"id":"opaque-id-from-packet","turn":1,"facts":[1,0.5,1,0],"usefulness":7,"wrong":1,"major":0}
```

```sh
python backend/benchmarks/heldout/run.py score "$heldout_run"
```

`operator/scores.json` gives status denominators, average fact coverage and usefulness on completed turns, wrong and major claims, invalid `path:line` citations, and timing and usage distributions summarized by medians and observation counts. Confirm claim support during grading because the citation check only tests whether the indicated path and line exist. Pair CodeGraph with each baseline within case, difficulty and repeat. Paired deltas include only conversations completed in both arms, and each metric has its own paired denominator. Report completion rates alongside those deltas. Treat repeated runs of the same prompt as repeated measurements of one case.

Keep both output directories and any provider logs private. Publish only protocol, fixture code, and aggregate results cleared for sharing. [RESULTS.md](RESULTS.md) records the verification performed for this implementation and the conditions still needed to evaluate the Opus claims.
