"""Score the held-out gates from the raw results and both reviewers' labels.

    python3 -m benchmarks.guardrails.score
"""

from __future__ import annotations

import json
from collections import Counter, defaultdict
from pathlib import Path

ROOT = Path(__file__).parent / "results" / "held-out"
REPOS = ("gramps", "ef-cms", "bytebase", "photoprism", "opentripplanner")


def _labels(reviewer: str) -> dict:
    return json.loads((ROOT / "labels" / f"reviewer-{reviewer}.json").read_text())


def _evidence(a: str, b: str) -> str:
    """What either reviewer found; a direct conflict counts as nothing found."""
    found = {a, b} - {"none"}
    return found.pop() if len(found) == 1 else "none"


def score(name: str, label: dict[str, str], evidence: dict[str, str]) -> None:
    pooled: Counter[str] = Counter()
    shares, by_rule = [], defaultdict(Counter)
    print(f"\n== {name}")
    for repo in REPOS:
        summary = json.loads((ROOT / repo / "summary.json").read_text())
        sample = [json.loads(line) for line in (ROOT / repo / "sample.jsonl").open()]
        counts = Counter(label[e["id"]] for e in sample)
        pooled += counts
        for event in sample:
            by_rule[repo, event["rule_id"]][label[event["id"]]] += 1
        scale = summary["events"] / len(sample) if sample else 0
        noisy = 100 * counts["noise"] * scale / summary["source_touching_changes"]
        if sample:
            shares.append(counts["real"] / len(sample))
        print(f"  {repo:16} events {summary['events']:3} judged {len(sample):3} "
              f"real {counts['real']:3} noise {counts['noise']:3}  noisy per 100 changes {noisy:.2f}")
    total = pooled["real"] + pooled["noise"]
    found = Counter(evidence.values())
    known = found["agrees"] + found["disagrees"]
    print(f"  G1 real {pooled['real']}/{total} = {pooled['real'] / total:.1%}; "
          f"mean of repositories {sum(shares) / len(shares):.1%}")
    print(f"  G2 agrees {found['agrees']}/{known} = {found['agrees'] / known:.1%}")
    for (repo, rule), counts in sorted(by_rule.items()):
        print(f"     {repo} {rule}: {counts['real']} real, {counts['noise']} noise")


def main() -> None:
    reviews = {r: _labels(r) for r in "ab"}
    a, b = ({e["id"]: e for e in reviews[r]["events"]} for r in "ab")
    for name, side in (("Reviewer A", a), ("Reviewer B", b)):
        score(name, {i: e["label"] for i, e in side.items()}, {i: e["evidence"] for i, e in side.items()})
    # Disagreements are noise. None had evidence that maintainers agreed with the flag.
    combined = {i: "real" if a[i]["label"] == b[i]["label"] == "real" else "noise" for i in a}
    assert not any(a[i]["label"] != b[i]["label"] and "agrees" in (a[i]["evidence"], b[i]["evidence"]) for i in a)
    score("Combined (decides)", combined, {i: _evidence(a[i]["evidence"], b[i]["evidence"]) for i in a})

    rows = [r for repo in REPOS for r in json.loads((ROOT / repo / "proposals.json").read_text())["documented"]]
    followed = [r for r in rows if r["mostly_followed"]]
    contradicting = {
        (p["repo"], p["phase"], p["id"]) for r in reviews.values() for p in r["proposals"] if p["contradicts"]
    }
    print(f"\n  G4 proposed {sum(r['proposed'] for r in followed)}/{len(followed)}; "
          f"contradicting {len(contradicting)}/{len(reviews['a']['proposals'])}")


if __name__ == "__main__":
    main()
