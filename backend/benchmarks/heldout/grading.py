"""Prepare blind grading packets and score paired conversations locally."""

import hashlib
import math
import re
import secrets
from collections import defaultdict
from pathlib import Path
from random import SystemRandom
from statistics import mean, median

from fixture import HERE, VARIANTS
from run import ARMS, load, write


STATUSES = ("ok", "error", "timeout", "unrun")
COUNTERS = (
    "requests", "tool_calls", "input_tokens", "output_tokens", "cache_read_tokens",
    "cache_write_tokens",
)
METRICS = ("seconds", "cost_usd", *COUNTERS)
CITATION = re.compile(
    r"(?<![\w./-])(/?(?:[\w.-]+/)*[\w.-]+\.py):(\d+)(?:-L?(\d+))?"
)


def fingerprint(data: object) -> str:
    from json import dumps

    return hashlib.sha256(dumps(data, sort_keys=True).encode()).hexdigest()


def read_rows(path: Path, id_field: str) -> dict:
    from json import loads

    result = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        row = loads(line)
        index = (row[id_field], row["turn"])
        if type(index[1]) is not int or index in result:
            raise ValueError(f"Invalid or duplicate turn in {path.name}")
        result[index] = row
    return result


def _expected(plan: dict) -> set[tuple[str, int]]:
    return {
        (run["run"], turn)
        for run in plan["runs"]
        for turn in range(1, len(run["prompts"]) + 1)
    }


def _answer_rows(work: Path, plan: dict) -> dict:
    answers = read_rows(work / "operator" / "answers.jsonl", "run")
    if set(answers) != _expected(plan):
        raise ValueError("Provide an explicit answer or status for every planned turn")
    for row in answers.values():
        status, answer = row["status"], row.get("answer")
        if status not in STATUSES or (
            status == "ok" and (not isinstance(answer, str) or not answer.strip())
        ) or (status != "ok" and answer is not None):
            raise ValueError("Invalid answer or status")
        metrics = row.get("metrics", {})
        if metrics.keys() - set(METRICS):
            raise ValueError("Unknown metric")
        for name, value in metrics.items():
            if value is None:
                continue
            allowed_types = (int,) if name in COUNTERS else (int, float)
            if type(value) not in allowed_types or value < 0 or not math.isfinite(value):
                raise ValueError(f"Invalid {name} value")
        if status == "unrun" and any(value is not None for value in metrics.values()):
            raise ValueError("An unrun turn cannot have measured metrics")
    return answers


def make_packet(work: Path, plan: dict) -> None:
    answers = _answer_rows(work, plan)
    operator = work / "operator"
    blind = work / "blind"
    if (operator / "blind-map.json").exists() or blind.exists():
        raise FileExistsError("This run already has a grading packet")
    rubric = load(HERE / "rubric.json")
    groups = {}
    mapping = {}
    for run in plan["runs"]:
        case, variant = run["case"], run["variant"]
        group = groups.setdefault(
            (case, variant),
            {"case": case, "variant": variant, "prompts": run["prompts"], "facts": rubric[case]},
        )
        opaque_id = secrets.token_hex(12)
        mapping[opaque_id] = run["run"]
        group.setdefault("conversations", []).append({
            "id": opaque_id,
            "answers": [
                answers[run["run"], turn].get("answer")
                for turn in range(1, len(run["prompts"]) + 1)
            ],
        })
    packet_groups = list(groups.values())
    rng = SystemRandom()
    rng.shuffle(packet_groups)
    for group in packet_groups:
        rng.shuffle(group["conversations"])

    blind.mkdir(mode=0o700)
    write(blind / "packet.json", {"groups": packet_groups})
    write(operator / "blind-map.json", {
        "mapping": mapping,
        "inputs_sha256": fingerprint({"plan": plan, "answers": list(answers.values())}),
        "rubric_sha256": fingerprint(rubric),
    })
    print(f"Created a blind packet for {len(mapping)} conversations.")


def _grades(work: Path, mapping: dict, answers: dict, runs: dict, rubric: dict) -> dict:
    rows = read_rows(work / "blind" / "grades.jsonl", "id")
    expected = {
        (opaque, turn)
        for opaque, run in mapping.items()
        for turn in range(1, len(runs[run]["prompts"]) + 1)
        if answers[run, turn]["status"] == "ok"
    }
    if set(rows) != expected:
        raise ValueError("Grade every successful turn exactly once and leave other turns ungraded")
    grades = {}
    for (opaque, turn), row in rows.items():
        run = mapping[opaque]
        scores = row["facts"]
        expected_facts = rubric[runs[run]["case"]][turn - 1]
        if len(scores) != len(expected_facts) or any(
            type(value) not in (float, int) or value not in (0, 0.5, 1) for value in scores
        ):
            raise ValueError("Each rubric fact needs a score of 0, 0.5 or 1")
        wrong, major, usefulness = (row[key] for key in ("wrong", "major", "usefulness"))
        if any(type(value) is not int for value in (wrong, major, usefulness)) or not (
            0 <= major <= wrong and 1 <= usefulness <= 10
        ):
            raise ValueError("Invalid usefulness or wrong claim count")
        grades[run, turn] = {
            "facts_pct": 100 * mean(scores),
            "usefulness": usefulness,
            "wrong": wrong,
            "major": major,
        }
    return grades


def _citation_counts(answer: str, sources: dict[str, int]) -> dict:
    citations = set(CITATION.findall(answer))
    invalid = 0
    for path, start, end in citations:
        first, last = int(start), int(end or start)
        if not 1 <= first <= last <= sources.get(path, 0):
            invalid += 1
    return {"citations": len(citations), "invalid_citations": invalid}


def _metric_summary(rows: list[dict]) -> dict:
    quality = [row for row in rows if row["status"] == "ok"]
    stats = {}
    for name in METRICS:
        values = [row[name] for row in rows if row.get(name) is not None]
        stats[name] = {"n": len(values), "median": median(values) if values else None}
    return {
        "statuses": {status: sum(row["status"] == status for row in rows) for status in STATUSES},
        "mean_facts_pct": mean(row["facts_pct"] for row in quality) if quality else None,
        "mean_usefulness": mean(row["usefulness"] for row in quality) if quality else None,
        **{
            name: sum(row[name] for row in quality)
            for name in ("wrong", "major", "citations", "invalid_citations")
        },
        "per_turn_metrics": stats,
    }


def _paired(rows: list[dict]) -> dict:
    blocks = defaultdict(lambda: defaultdict(list))
    for row in rows:
        blocks[row["case"], row["variant"], row["repeat"]][row["arm"]].append(row)
    output = {}
    metrics = ("facts_pct", "usefulness", "wrong", "major", "invalid_citations", *METRICS)
    for baseline in ("plain", "minimal"):
        complete_pairs = 0
        deltas = {metric: [] for metric in metrics}
        for arms in blocks.values():
            left, right = arms["codegraph"], arms[baseline]
            if not left or not right or any(row["status"] != "ok" for row in left + right):
                continue
            complete_pairs += 1
            for metric in metrics:
                if all(row.get(metric) is not None for row in left + right):
                    aggregate = mean if metric in {"facts_pct", "usefulness"} else sum
                    deltas[metric].append(
                        aggregate(row[metric] for row in left) - aggregate(row[metric] for row in right)
                    )
        output[baseline] = {
            "complete_pairs": complete_pairs,
            "planned_pairs": len(blocks),
            "codegraph_minus_baseline": {
                metric: {"n": len(values), "mean": mean(values) if values else None}
                for metric, values in deltas.items()
            },
        }
    return output


def score(work: Path, plan: dict) -> None:
    answers = _answer_rows(work, plan)
    rubric = load(HERE / "rubric.json")
    blind_map = load(work / "operator" / "blind-map.json")
    if blind_map["inputs_sha256"] != fingerprint({"plan": plan, "answers": list(answers.values())}):
        raise ValueError("Plan or answers changed after blinding")
    if blind_map["rubric_sha256"] != fingerprint(rubric):
        raise ValueError("Rubric changed after blinding")
    runs = {run["run"]: run for run in plan["runs"]}
    grades = _grades(work, blind_map["mapping"], answers, runs, rubric)
    sources = {}
    for variant in VARIANTS:
        repo = work / "repos" / variant
        sources[variant] = {
            path.relative_to(repo).as_posix(): len(path.read_text(encoding="utf-8").splitlines())
            for path in repo.rglob("*.py")
        }

    rows = []
    for (run, turn), answer in answers.items():
        meta = runs[run]
        row = dict(
            run=run, turn=turn, status=answer["status"], case=meta["case"], variant=meta["variant"],
            repeat=meta["repeat"], arm=meta["arm"], **answer.get("metrics", {}),
        )
        if row["status"] == "ok":
            row.update(grades[run, turn], **_citation_counts(answer["answer"], sources[meta["variant"]]))
        rows.append(row)

    slices = {"all": rows}
    slices.update({variant: [row for row in rows if row["variant"] == variant] for variant in VARIANTS})
    slices.update({case: [row for row in rows if row["case"] == case] for case in rubric})
    report = {
        label: {
            "arms": {
                arm: _metric_summary([row for row in subset if row["arm"] == arm]) for arm in ARMS
            },
            "paired": _paired(subset),
        }
        for label, subset in slices.items()
    }
    write(work / "operator" / "scores.json", {"summary": report, "turn_metrics": rows})
    print("Scored the blind grades and recorded paired denominators.")
