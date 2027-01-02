# Local verification

The pinned desktop base was `e4b48ef8615bd407da24e43ea9341cc2efebc466`. The live probe used Python 3.13.5 on arm64 macOS, Neo4j 2026.07.1 with its bundled GDS plugin, ripgrep 16.0.0, seed 61917, and three repetitions. Both 45-file repositories passed the independent Python oracle before ingestion. The run completed 84 observations and 108 tool calls across seven probes, two variants and two arms.

| Fixture | Arm | Expected file mentions | Other file mentions | Standalone argument shown |
|---|---|---:|---:|---:|
| Control | CodeGraph | 45/48 | 0 | 0/3 |
| Control | ripgrep | 45/48 | 3 | 3/3 |
| Hard | CodeGraph | 27/48 | 99 | 3/3 |
| Hard | ripgrep | 45/48 | 201 | 3/3 |

Each expected mention belongs to a single probe, so repeating an identical probe repeats its denominator. Other file mentions count distinct paths within each probe and include files outside the hand-listed target set. A file mention can be a reference, a search hit, or evidence opened to the model. The argument column requires the actual source line in the tool response.

- With the distinctive receipt name, both tools mentioned all three expected files in each receipt probe. With the common name, CodeGraph mentioned zero of the three in both probes on all repeats. In the hard caller probe, CodeGraph showed 32 other paths while ripgrep showed 33 other paths plus the three expected ones. The graph relation truncated the results on this query. The broad search returned far less text than ripgrep and still missed the target path.
- CodeGraph mentioned the concrete depot file on the explicit-branch control and omitted it on the dispatch-table fixture, while both arms consistently surfaced the busy guard and handler files.
- On the scoped manifest search, CodeGraph showed the standalone argument for the hard fixture, where the identifier also appears in a local assignment. On the control it omitted the standalone argument of the directly passed callable, while ripgrep showed it.

A separate one-repeat compatibility run against each sibling commit used archived backend trees and the same fixture snapshots. Each completed 28 observations. `8d2b2dc` matched the base mention and argument counts. `27bcfe9` surfaced the standalone control argument and raised control coverage from 15/16 to 16/16 expected mentions. Hard coverage remained 9/16 in both runs. The timed comparisons across these short smoke runs would be sensitive to machine load. The benchmark calls the published search and relations tool interfaces. The sibling commits are separate from this branch.

Verification also completed the two benchmark harness tests, including a private blind-packet and paired-scoring round trip with synthetic records, and Ruff. The backend suite had 897 passes and 91 skips with no configured database. A targeted run of parser resolution, retrieval comparison, search, relations and read tests against a private live Neo4j had 176 passes.

## Remaining model experiment

The local observations are tool retrieval measurements. Claude Code 2.1.352 was present, and the authorized verification used zero model calls and incurred zero provider spend. Fact coverage, usefulness, claim accuracy, token use, provider cost and end-to-end latency remain unmeasured. The synthetic scoring test checks the plumbing only.

A real Opus 5.6 comparison requires an authorized provider session with that exact model available in both desktop handoff and CLI, matched client settings, an isolated evaluation workspace, and a separate grader with the frozen rubric and source snapshots. Execute the scheduled turns, collect private per-turn metrics, then grade the shuffled packet before unblinding. To test the original report's proposed thresholds, check for at least 98% fact coverage, usefulness within 0.3 of plain Claude, zero major wrong claims, at least 25% lower cost, and median response time of 45 seconds or less.

The fixture covers a single language and a small, deliberately structured application. Repeated names are generated, and the receipt pair changes both name frequency and import spelling. Fixed tool inputs test the evidence under known searches, while model success depends on choosing productive queries and following up. Repetition reduces sensitivity to noise but adds no independent cases. The probes bypass the desktop transport and do not reproduce oversized response delivery or client startup. A broader model comparison needs fresh cases and pinned real repositories. Once these fixtures are used to tune the product, reserve further unseen variants for release validation.
