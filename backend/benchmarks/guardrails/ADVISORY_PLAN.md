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
