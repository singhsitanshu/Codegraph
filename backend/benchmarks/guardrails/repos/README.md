# Repositories and their written rules

Each `.yml` file here holds import rules that a project's maintainers wrote down,
copied with a quote, a permalink and a date. The engine was not run, and no
violations were looked for, while these were chosen and written.

| Repository | Language | Split | Rules | Phases | Window | First-parent commits | Enforced in the window? |
| --- | --- | --- | --- | --- | --- | --- | --- |
| gramps-project/gramps | Python | held-out | 1 | 1 | 2026-04-06 to 2026-12-23 | 432 | no |
| ustaxcourt/ef-cms | TypeScript | held-out | 2 | 4 | 2022-03-01 to 2026-12-20 | 1846 | no |
| bytebase/bytebase | TypeScript | held-out | 1 | 1 | 2026-07-21 to 2026-12-23 | 1735 | yes, throughout (quietness control) |
| photoprism/photoprism | Go | held-out | 1, then 3 | 3 | 2025-09-15 to 2026-12-23 | 3560 | no |
| opentripplanner/OpenTripPlanner | Java | held-out | 1, then 2 | 6 | 2020-03-25 to 2026-03-20 | 4000 | Raptor rule from 2022-11-01; config rule no |
| lablup/backend.ai | Python | dev | 4 | 1 | 2026-02-24 to 2026-07-20 | 1259 | two rules yes; layers and data no, until 2026-07-10 for some paths |
| go-gitea/gitea | Go | dev | 1 (10 pairs) | 1 | 2021-11-23 to 2023-09-07 | 4000 | no |
| JabRef/jabref | Java | dev | 3 | 9 | 2020-01-07 to 2024-06-10 | 4000 | partly, by a test |

"Rules" counts the rules in force in a phase. A `layers` rule becomes one rule per
pair: 10 for gitea, 6 for backend.ai.

`clone` names a bare, full clone. To recreate one:
`git clone --bare <url> <clone>`.

## How repositories were chosen

- The maintainers state a boundary between paths inside the repository, in firm words
  ("must not", "should only"). Vague advice was left out.
- It can be checked from direct imports. Rules about third-party packages, kinds of
  class, or indirect dependencies were left out and are listed in each file's `notes`.
- Preference went to rules that were written down but not enforced by a tool.
- **Window start:** the first commit on the default branch that contains the rule text.
- **Window end:** the earliest of the rule text being removed, the main unenforced rule
  becoming enforced (backend.ai), 4000 first-parent commits, or the head of the clone.
- A new phase starts when the text, the stated exceptions or the paths change.

## How the split was made

Decided before anything was run. Take the sha256 of `owner/repo`. In each language the
lowest hash is held-out. Of the four left, the lowest is also held-out. The other three
are dev.

| Language | Lower hash | Higher hash |
| --- | --- | --- |
| Python | gramps `214a91c6` | backend.ai `c5146d62` |
| TypeScript | ef-cms `0fa7a16c` | bytebase `510d9a7f` (lowest of the four left) |
| Go | photoprism `869c4307` | gitea `d3f1137f` |
| Java | OpenTripPlanner `3c874dd5` | JabRef `7b866354` |

## Known weak points

- **Held-out may give fewer than 20 events.** The split put two of the largest
  unenforced repositories, gitea and backend.ai, in dev. Of the held-out five, bytebase
  is enforced throughout, gramps has a short window and one rule, and OpenTripPlanner's
  Raptor rule is enforced for most of its window.
- **ef-cms:** the 2021 text names layers, not paths. The mapping to paths is ours until
  the 2026 text, which names them.
- **photoprism:** the cluster rule was softened to "avoid importing" from 2025-09-24 to
  2026-04-09. It is kept in force; the change is in the notes.
- **JabRef:** the prose and an ignored test disagree about cli and gui. The prose is used.
- **OpenTripPlanner:** the text excepts "a few utility functions" without naming them.
  All of `util`, `framework` and the `utils` module is let through.

## Glob check

Every glob was matched against the file list at the first and last commit of its phase.
All modules match at both ends, with one exception: photoprism's `instance` package was
added just after the text that mentions it. Some single globs match at one end only,
because a package was added or removed during the phase (OpenTripPlanner, JabRef).

## Candidates not used

| Candidate | Reason |
| --- | --- |
| nolar/kopf, openedx/openedx-core, microsoft/vscode | Always enforced; the two places for that were limited |
| saleor/saleor | Rule written 2026-07-23, only 174 commits since |
| CERTCC/Vultron | Enforced by tests 87 commits after the rule was written |
| Tracer-Cloud/opensre | Enforced before it was documented, with a long ignore list |
| LearningCircuit/local-deep-research | Enforced before it was documented |
| worldmonitor | Rule is recent and narrow |
| zulip, wandb, sentry | No general path rule found |
| openedx-platform, commcare-hq | No explicit rule in the pages checked |
| home-assistant, mattermost, grafana, kibana, spack, anki, airflow, langchain | No suitable rule found by search; not read in full |
| backstage, PostHog, OpenMetadata, langflow | Too large; not pursued |
