# Architecture guardrails: results

> **Closed on 2026-12-23. Not merged.** Blocking on documented rules failed its gates (below), and
> so did two advisory versions ([ADVISORY_PLAN.md](ADVISORY_PLAN.md)). No real team was asked.
> If anything is reused, it should be the import engine: `app/guardrails/languages/`,
> `snapshot.py`, `graph.py` and the types they need from `model.py`. Look first at why 21%
> of Apache Iceberg's non-test imports do not resolve.

**Verdict: rethink.** Three of the four gates fixed in advance failed, on data that met
the minimum size. Enforcing rules transcribed from documentation, as tested here, flags
too much that maintainers would not agree with. No product should be built on it as is.

Reproduce the scores with `python3 -m benchmarks.guardrails.score`. Method and gates are
in [PLAN.md](PLAN.md).

## Gates

Held-out repositories only. Engine frozen at `c2ba3e4` before the run.

| Gate | Needed | Reviewer A | Reviewer B | **Combined** | |
| --- | --- | --- | --- | --- | --- |
| G1 Flags are real, pooled | 80% | 68.6% (35/51) | 45.1% (23/51) | **45.1% (23/51)** | **fail** |
| G1 Average per repository | 70% | 78.7% | 62.7% | **62.7%** | **fail** |
| G2 Maintainers agree | 80% | 20.0% (6/30) | 30.8% (4/13) | **22.6% (7/31)** | **fail** |
| G3 Noisy flags per 100 changes, worst repository | at most 1 | 1.31 | 1.40 | **1.40** | **fail** |
| G4 Documented rules proposed from code | 50% | | | **62.5% (5/8)** | pass |
| G4 Proposals contradicting the docs | at most 20% | 0/80 | 0/80 | **0/80** | pass |

- Combined counts a disagreement as noise, as the plan says, unless evidence shows the
  maintainers agreed with the flag. None of the 12 disagreements had such evidence.
- Each reviewer alone also fails G1, G2 and G3, so the verdict does not depend on that rule.
- The 95% interval for the pooled 45.1% is roughly 32% to 59%. It treats events as
  independent, which they are not: many repeat one pattern.
- The reviewers gave the same label to 39 of 51 events (kappa 0.55, moderate).

## By repository

| Repository | Language | Changes checked | Flagged | Judged | Real | Noise | Noisy per 100 |
| --- | --- | --- | --- | --- | --- | --- | --- |
| gramps | Python | 135 | 0 | 0 | | | 0 |
| ef-cms | TypeScript | 1,367 | 25 | 25 | 13 | 12 | 0.88 |
| bytebase | TypeScript | 1,289 | 0 | 0 | | | 0 |
| photoprism | Go | 2,169 | 1 | 1 | 1 | 0 | 0 |
| OpenTripPlanner | Java | 1,830 | 40 | 25 | 9 | 16 | 1.40 (scaled) |
| **Total** | | **6,790** | **66** | **51** | **23** | **28** | |

| Rule | Real | Noise |
| --- | --- | --- |
| photoprism: `pkg` must not import `internal` | 1 | 0 |
| ef-cms: entities depend on nothing | 5 | 1 |
| ef-cms: interactors must not import persistence | 8 | 10 |
| ef-cms: business code must not import outer layers | 0 | 1 |
| OpenTripPlanner: modules must not use config | 7 | 11 |
| OpenTripPlanner: Raptor is isolated | 2 | 5 |

## Why flags were noise

| Cause | Events |
| --- | --- |
| **The rule had gone stale.** ef-cms documents that interactors must not import persistence, but the team says it "moved away from" the pattern that rule relies on (issue 9697). | 9 |
| **Setup code.** OpenTripPlanner's dependency-injection classes exist to read config and pass it on. The rule was not aimed at them. | 7 |
| **An exception too vague to encode.** Its docs allow Raptor "a few utility functions" without naming them. A text helper lived outside the folders we let through. | 5 |
| **Config code outside the config folder.** A maintainer had asked for these classes to live with their module. | 3 |
| **The imported code moved,** and the file importing it was only updated. One of these is our defect, below. | 3 |
| **Mixed setup and config code,** where the reviewers disagreed. | 1 |

- 25 of 28 come from the written rule not matching what the team means today. Neither
  reviewer reported an import read or resolved wrongly in the judged events.
- The ef-cms issue is dated February 2026, after all nine of the flagged changes. A
  commit from January 2025 already moves "in favor of direct imports". The two reviewers
  labelled these nine differently (A `real`, B `noise`), but both recorded that the
  maintainers disagree. Counting all nine as real gives 63%, still a fail.

## What worked

- **Some catches were exactly right.** Maintainers later removed flagged imports in commits
  titled "Remove 'illegal' dependencies from Raptor" and "Remove forbidden dependency from
  flex domain to OTP configuration". In photoprism the import was removed minutes later.
- **Suggestions held up.** 5 of 8 rules the code mostly followed were proposed from code
  alone, and neither reviewer found a proposal that contradicts the documentation.
- **Accepting every proposal unread stays fairly quiet:** 92 flags in 6,790 changes (0
  gramps, 45 ef-cms, 9 bytebase, 7 photoprism, 31 OpenTripPlanner). Nobody judged whether
  those flags are right, so this shows volume, not quality.
- **It is practical to run.** Replaying the up to 4,000 changes per repository took under 8 minutes each.

## Known defect

If one change moves a whole folder **and** updates that folder's path in the rules, the old
code is compared against the new path, so existing violations look new. This caused one
noise event (ef-cms `4140d23251`). It is not fixed; fixing it does not alter the verdict.

## Limits

- **No maintainer was asked.** Both reviewers are AI models from one vendor, and their
  evidence comes from commits, issues and pull requests.
- **Two projects decide the result.** 65 of 66 flags come from ef-cms and OpenTripPlanner.
- **G4 rests on 8 rules**, and both OpenTripPlanner rules were missed.
- **One TypeScript, one Go and one Java project** produced every flag; Python produced none.
- **The improved suggestions are untested.** After the freeze they went from 12 to 17 of 20
  on the dev repositories they were tuned on. That says little about new ones.

## What to rethink

The original bet was that suggesting rules sets Codegraph apart. That is the part that
survived. What failed is treating documentation as the rule. A next version could:

1. Propose rules from code and enforce only those a person confirms.
2. Make the first wrong flag cheap: offer a one-line exception and remember it. One
   exception for setup folders would have covered 7 of the 28 noise events.
3. Notice when a rule has gone stale. Repeated crossings merged by the team should prompt
   "is this still your rule?" and stop blocking.

This is a hypothesis fitted to these failures, not a result. Even with the setup and utility
exceptions added and the stale rule dropped after the fact, 23 of 30 events (77%) would be
real, still under the bar. Testing it needs fresh repositories, new gates, and ideally one
or two teams confirming their own rules.
