# Second attempt: advise, do not block

Follows the rethink in [RESULTS.md](RESULTS.md). Written before any of the 92 flags below
was judged. The marks must not be changed after a result is seen.

## What changed

- Rules come from the code, not from documentation.
- A crossing produces a **note** on the pull request, such as "this adds the first import
  from `pkg` to `internal`". The change can be fine; the note only has to be true and worth
  a glance. A team may later make a chosen rule blocking.

## Step 1: screen the "accept every suggestion" run

All 92 flags produced when every proposal of the frozen engine (`c2ba3e4`) was accepted
unread. These repositories are no longer fresh, and the reviewers are AI models, so
passing only earns the right to ask real teams. It is not evidence that teams want this.

Two reviewers label each flag without seeing each other's work:

| Label | Meaning |
| --- | --- |
| `useful` | True, and someone reviewing this change would want to know it |
| `harmless` | True, but tells the reviewer little |
| `annoying` | Untrue, misleading, or so obviously pointless that it would teach people to ignore the notes |

Also `true` or `false`: did this change really add that crossing? When the reviewers
differ, the worse answer counts.

| | Mark | Pass |
| --- | --- | --- |
| S1 | Notes are true | at least 95% |
| S2 | Notes are useful | at least 50% |
| S3 | Notes are annoying | at most 20% overall, and at most a third in any repository with 5 or more |
| S4 | Notes are rare | at most 5 per 100 source-touching changes in every repository |

All four must pass to go to step 2. S4 is already known to pass (worst case 3.3); it is
listed for completeness and carries no weight as evidence.

## Step 2: ask real teams

Two or three teams, each with at least three active contributors, none of them the author
of this tool. A person runs the conversation; AI answers do not count. Each team sees, for
its own repository, up to 10 proposed rules and up to 10 past notes, and is asked about
each. Then it is offered a two-week trial.

| | Mark | A team passes when |
| --- | --- | --- |
| T1 | Rules are recognisable | it confirms at least 3 proposed rules, as they are or lightly edited |
| T2 | Notes were wanted | it would have wanted at least half of the past notes shown |
| T3 | It stays on | it says it would leave it on, and after two weeks it still is |

- **Continue:** at least two teams pass all three.
- **Drop guardrails:** fewer than two teams say they would leave it on, or fewer than two
  still have it on after two weeks. Reuse the import engine for the visual pull request
  review instead.
- **In between** (kept on, but T1 or T2 missed): fix what they named and ask once more, then
  decide by the same marks.

---

## Outcome of step 1: failed

| | Mark | Needed | Reviewer A | Reviewer B | Combined |
| --- | --- | --- | --- | --- | --- |
| S1 | True | 95% | 99% | 92% | **91%** |
| S2 | Useful | 50% | 35% | 14% | **12%** |
| S3 | Annoying | at most 20% | 29% | 53% | **53%** |

Real teams will not be shown this version. Looking back at the same flags, which explains
the result but cannot overturn it:

| Crossings before this change | Notes | Useful | Annoying |
| --- | --- | --- | --- |
| None: the first | 26 | 38% | 8% |
| 1 to 5 | 22 | 0% | 36% |
| More than 5 | 44 | 2% | 89% |

Other noise came from imports used only as types, files that merely moved, and test
helpers outside the usual test folders.

## Step 1b: one final screen, on fresh repositories

Written before the narrower version was built or any repository below was chosen.

**The tool under test** speaks only when a boundary the code has kept so far is crossed
for the first time, by an import that exists at run time and that this change really
added. It is silent about later crossings, moved code, type-only use and tests.

**Repositories:** two each for Python, TypeScript, Go and Java, none used before in this
work, by anyone. Take the 100 most starred GitHub results for `language:L stars:2000..20000
pushed:>2026-12-01 archived:false size:<400000`, order them by sha256 of `owner/name`, and
take the first two with at least 300 non-test source files of that language and at least
1,500 first-parent commits. Replay the last 1,500. Rules are proposed from the code at the
start of each window. Each 500 commits the proposals are refreshed, as a live install would
do by reading the base commit. Results are not looked at until all eight are chosen.

**Marks:** S1 to S4 as above, same labels, same worse-answer rule, two reviewers who have
not seen step 1. Up to 60 notes are judged, chosen by hash order; if there are fewer than
20, the outcome is inconclusive.

- **Pass:** prepare step 2 with real teams.
- **Fail:** drop guardrails. There is no third version. Reuse the import engine for the
  visual pull request review.
- **Inconclusive:** too quiet to matter in 12,000 changes, so treated as a fail.

### Freeze

The tool for step 1b is frozen at `9df0832`. The eight repositories were picked before that by
script, and nothing had been run on them. Test-only imports do not count towards "first";
the note says "outside tests" when they exist. That was decided before the freeze.

## Outcome of step 1b: failed. Guardrails stops here.

13 notes in 8,867 source-touching changes, under the minimum of 20. That was defined in
advance as inconclusive and treated as a fail. The 13 were judged anyway, for information:

| | Mark | Needed | Reviewer A | Reviewer B | Combined |
| --- | --- | --- | --- | --- | --- |
| S1 | True | 95% | 100% | 100% | 100% (13 of 13) |
| S2 | Useful | 50% | 38% | 23% | **23% (3 of 13)** |
| S3 | Annoying | at most 20% | 0% | 8% | 8% (1 of 13) |
| S4 | Notes per 100 changes, worst repository | at most 5 | | | 0.5 |

So the quality does not argue against the volume: S2 fails under either reviewer alone.
Four of the eight repositories produced no note, and seven notes came from one.

The two screens pull against each other. Speaking often was annoying (53%); speaking only
when it is most likely to matter was accurate and polite, but gave about one useful note
in 3,000 changes. No real team was asked, because step 2 required passing this screen.

**What is proven and worth keeping:** the import engine. It reads four language families
from git alone, resolves about 98% or more of non-test imports in seven of the eight fresh
repositories (Iceberg: 79%), and all 13 notes it produced here were judged true.
