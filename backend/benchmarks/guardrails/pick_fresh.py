"""Choose the final screen's repositories by the rule in ADVISORY_PLAN.md, not by hand.

    python3 -m benchmarks.guardrails.pick_fresh --clones DIR --out picks.json
"""

from __future__ import annotations

import argparse
import hashlib
import json
import subprocess
from pathlib import Path

from app.guardrails.rules import DEFAULT_EXCLUDE, path_matcher

LANGUAGES = {"python": (".py",), "typescript": (".ts", ".tsx"), "go": (".go",), "java": (".java",)}
PER_LANGUAGE, MIN_FILES, WINDOW = 2, 300, 1500
# Repositories anyone on this work has run the engine on, read, or considered.
SEEN = frozenset(
    name.lower() for name in (
        "gramps-project/gramps ustaxcourt/ef-cms bytebase/bytebase photoprism/photoprism "
        "opentripplanner/OpenTripPlanner lablup/backend.ai go-gitea/gitea JabRef/jabref nolar/kopf "
        "openedx/openedx-core openedx/openedx-platform microsoft/vscode saleor/saleor CERTCC/Vultron "
        "Tracer-Cloud/opensre LearningCircuit/local-deep-research koala73/worldmonitor zulip/zulip "
        "wandb/wandb getsentry/sentry dimagi/commcare-hq home-assistant/core mattermost/mattermost "
        "grafana/grafana elastic/kibana spack/spack ankitects/anki apache/airflow langchain-ai/langchain "
        "backstage/backstage PostHog/posthog open-metadata/OpenMetadata langflow-ai/langflow google/guava "
        "TanStack/query colinhacks/zod pypa/pip openai/openai-python psf/requests fastapi/fastapi"
    ).split()
)


def _run(*command: str) -> str:
    return subprocess.run(command, check=True, capture_output=True, text=True).stdout


def _candidates(language: str) -> list[dict]:
    query = f"language:{language} stars:2000..20000 pushed:>2026-12-01 archived:false size:<400000"
    found = json.loads(_run("gh", "api", "-X", "GET", "search/repositories", "-f", f"q={query}",
                            "-f", "sort=stars", "-f", "order=desc", "-f", "per_page=100"))["items"]
    return sorted(found, key=lambda r: hashlib.sha256(r["full_name"].encode()).hexdigest())


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--clones", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    excluded = path_matcher(DEFAULT_EXCLUDE).matches
    picks, log = [], []
    for language, extensions in LANGUAGES.items():
        taken = 0
        for repo in _candidates(language):
            name = repo["full_name"]
            if taken == PER_LANGUAGE:
                break
            if name.lower() in SEEN:
                log.append(f"{name}: seen before")
                continue
            clone = args.clones / f"{name.replace('/', '__')}.git"
            if not clone.exists():
                _run("git", "clone", "-q", "--bare", "--single-branch", "--filter=blob:none",
                     f"https://github.com/{name}.git", str(clone))
            files = _run("git", "-C", str(clone), "ls-tree", "-r", "--name-only", "HEAD").splitlines()
            sources = sum(f.endswith(extensions) and not excluded(f) for f in files)
            chain = _run("git", "-C", str(clone), "rev-list", "--first-parent", "HEAD").split()
            if sources < MIN_FILES or len(chain) < WINDOW:
                log.append(f"{name}: {sources} source files, {len(chain)} first-parent commits")
                continue
            picks.append({"name": name, "language": language, "clone": clone.name,
                          "since": chain[WINDOW] if len(chain) > WINDOW else chain[-1], "until": chain[0]})
            log.append(f"{name}: PICKED, {sources} source files, {len(chain)} first-parent commits")
            taken += 1
    args.out.write_text(json.dumps({"picks": picks, "log": log}, indent=2) + "\n")
    print("\n".join(log))


if __name__ == "__main__":
    main()
