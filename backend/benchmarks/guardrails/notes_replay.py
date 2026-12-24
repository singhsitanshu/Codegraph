"""Collect the notes a pull request would have shown, using the shipped ``advise``.

    python3 -m benchmarks.guardrails.notes_replay --clones DIR --picks picks.json --out DIR

Nobody confirmed any rule. Proposals are read from the code at the start of the window and
refreshed every 500 commits, always from a commit before the change being checked.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
import time
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path
from typing import Any

from app.guardrails.cli import advise, propose
from app.guardrails.graph import GraphBuilder
from app.guardrails.report import _note_data
from app.guardrails.snapshot import GitRepository

REFRESH = 500


def replay(clone: str, name: str, since: str, until: str) -> dict[str, Any]:
    started, found, checked, proposals = time.monotonic(), [], 0, []
    with GitRepository(clone) as repo:
        builder = GraphBuilder(repo)
        ruleset = None
        for index, (commit, parent) in enumerate(repo.first_parent(since, until)):
            if index % REFRESH == 0:
                ruleset = propose(repo, builder, parent)
                proposals.append({"at": parent, "rules": [r.id for r in ruleset.rules]})
            if not any(builder.is_source(path) for path in repo.changed(parent, commit)):
                continue
            checked += 1
            for note in advise(repo, builder, parent, commit, ruleset).notes:
                key = f"{name}\0{commit}\0{note.rule.id}\0{note.source_module}\0{note.target_module}"
                date, subject = repo.commit_info(commit)
                found.append({
                    "id": hashlib.sha256(key.encode()).hexdigest()[:12],
                    "repo": name, "commit": commit, "date": date, "subject": subject,
                    **_note_data(note),
                    "module_paths": {m: ruleset.modules[m] for m in (note.source_module, note.target_module)},
                })
    return {"repo": name, "source_touching_changes": checked, "proposals": proposals, "notes": found,
            "seconds": round(time.monotonic() - started)}


def _job(args: tuple[str, str, str, str]) -> dict[str, Any]:
    return replay(*args)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--clones", type=Path, required=True)
    parser.add_argument("--picks", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    picks = json.loads(args.picks.read_text())["picks"]
    jobs = [(str(args.clones / p["clone"]), p["name"], p["since"], p["until"]) for p in picks]
    args.out.mkdir(parents=True, exist_ok=True)
    with ProcessPoolExecutor(8) as pool:
        for result in pool.map(_job, jobs):
            path = args.out / f"{result['repo'].replace('/', '__')}.json"
            path.write_text(json.dumps(result, indent=1) + "\n")
            print(result["repo"], result["source_touching_changes"], "changes,",
                  len(result["notes"]), "notes,", result["seconds"], "s", file=sys.stderr)


if __name__ == "__main__":
    main()
