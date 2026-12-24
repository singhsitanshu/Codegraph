# Architecture guardrails: does the idea hold up?

This plan was committed before the engine existed and before any repository was
replayed. The gates below must not be edited after a held-out result is seen. If
something has to change, add a dated entry under "Deviations" instead.

## Question

When a repository's documented architecture is turned into rules and replayed
over its real history, are the violations we flag ones its maintainers would
agree are real? And can Codegraph propose those rules from code alone?

## What is being tested

- **Rules** forbid imports from one set of paths to another. Direct imports only.
- **A violation** is an import that crosses a rule and that the change introduced.
  Existing violations are reported as debt and never fail a change.
- **Exempt by default:** type-only imports, tests, generated and vendored code.
- **An import that cannot be resolved with certainty is never a violation.** It is
  counted as unresolved, so silence is not mistaken for coverage.
- **No AI in the verdict.** Same commits and rules, same answer.

The existing call graph is not used: it links calls by name, has no import edges,
and its own docs call those links inferred. That is not good enough to block a merge.

## Method

1. A curator picks repositories that document their architecture, across Python,
   TypeScript, Go and Java, and transcribes the rules with a quote, a permalink and
   the date each rule was written. The curator does not run the engine.
2. Repositories are split into **dev** and **held-out**. Bugs are fixed and
   thresholds tuned on dev only. The engine is then frozen at a recorded commit.
3. The frozen engine replays each repository's first-parent history. Each change is
   compared with its parent, as a pull request check would do.
4. **Unit of judgement:** an *event*, meaning all new violations of one rule in one
   change. Above 25 events in one repository, 25 are sampled by hash order.
5. Two reviewers judge each held-out event independently. Neither built the engine.
   Disagreements are counted as noise unless direct maintainer evidence settles them.
6. Separately, the engine proposes rules from the code at the start of the window,
   and the proposals are compared with the documented rules.

### Labels

| Label | Meaning |
| --- | --- |
| `real` | The import exists, the documented text covers it, and no exception was in force. |
| `noise` | Wrong resolution, not covered by the text, covered by an exception, or the maintainers later relaxed the rule to permit it. |

Each event also records **maintainer evidence**, kept separate because reviewers are
not the maintainers: `agrees` (they later removed it because of the boundary, listed
it as debt, or objected to it), `disagrees` (they said it was fine or relaxed the
rule), or `none`.

## Gates (held-out repositories only)

| | Gate | Pass |
| --- | --- | --- |
| G1 | Flags are real | at least 80% of events `real` pooled, and at least 70% averaged per repository |
| G2 | Maintainers agree | of events with maintainer evidence, at least 80% `agrees` |
| G3 | Quiet | at most 1 noisy event per 100 source-touching changes, in every repository |
| G4 | Suggestions are useful | at least 50% of documented rules that the code mostly followed at the start are proposed, and at most 20% of proposals contradict the documentation |

- **Go:** all four pass.
- **Inconclusive:** fewer than 20 held-out events, or fewer than 10 with maintainer
  evidence. Reported as such, not rounded up to a go.
- **Rethink:** anything else.

Also reported, not gated: what happens if a team accepts every proposal unread, the
share of imports left unresolved, and replay time.

## Deviations and clarifications

The gates are unchanged. Everything here was written after the dev runs and before the
engine was run on any held-out repository.

- **"Introduced" is stricter than first planned.** On dev, refactors inside a forbidden
  module ("move user model into models/user") re-flagged every file that already
  imported it. A violation is now introduced only if the file did not already import
  that forbidden module, and the import did not just move from another file. This cut
  gitea from 49 events to 25.
- **G4 unit.** A `layers` rule counts as one rule per pair, as the engine expands it.
  *Mostly followed at the start* means at most 10% of the source files break it.
  *Proposed* means the proposals forbid at least half of the file pairs it forbids.
  Rules first documented mid-window are measured at the start of their phase.
  *Contradicts* means the text permits the import that a proposal forbids; the two
  reviewers judge that. Silence in the text is not a contradiction.
- **Exposure.** The curator, who chose the repositories and wrote the rules, did not run
  the engine. The JavaScript/Java developer reported running a trial script over the
  shared clones, held-out ones included; it printed nothing and led to no change. One
  developer had read access to all clones. No engine change was based on held-out code.
- **Freeze.** The engine is frozen at `c2ba3e4`, before any held-out run. A second round
  of dev tuning for proposals (transitive layers, shorter lists) was unfinished and is
  left out, so G4 is measured on the untuned proposals: 12 of 20 pairs on dev.
- **After the freeze.** That second round was finished once the held-out run was over,
  by a developer who was not shown held-out results. It reaches 17 of 20 pairs on dev.
  It does not count towards G4, because these repositories can no longer test it fairly.
  (An earlier version of this file gave the frozen dev figure as 11; that was a miscount.)
- **Reviewer B.** The first attempt, with an OpenAI model, failed on a usage limit before
  producing anything. At the project owner's request it was replaced by Claude Sonnet;
  reviewer A was Claude Opus. The two worked blind to each other, but models from one
  vendor may share blind spots.
- **Scaling.** Only 25 of OpenTripPlanner's 40 events were judged, so its G3 rate is the
  sampled noise share applied to all 40.
