"""Prepare or measure the CodeGraph held-out suite without contacting a model API."""

import argparse
import asyncio
import hashlib
import json
import platform
import subprocess
from pathlib import Path
from random import Random

from fixture import HERE, VARIANTS, prepare
from oracle import verify


ROOT = HERE.parents[2]
ARMS = ("codegraph", "plain", "minimal")
ANSWER_INSTRUCTION = (
    "Answer from the repository. Cite repository-relative path:line for the claims you make. "
    "Call out gaps in the evidence. Keep the answer concise."
)


def write(path: Path, data: object) -> None:
    with path.open("x", encoding="utf-8") as stream:
        json.dump(data, stream, indent=2)
        stream.write("\n")


def load(path: Path):
    return json.loads(path.read_text(encoding="utf-8"))


def digest(repo: Path) -> str:
    hasher = hashlib.sha256()
    for path in sorted(repo.rglob("*")):
        if path.is_symlink():
            raise ValueError("A fixture snapshot contains a symbolic link")
        if not path.is_file():
            continue
        hasher.update(path.relative_to(repo).as_posix().encode())
        hasher.update(b"\0")
        hasher.update(path.read_bytes())
        hasher.update(b"\0")
    return hasher.hexdigest()


def fixture_digests(repos: Path) -> dict[str, str]:
    return {variant: digest(repos / variant) for variant in VARIANTS}


def provenance() -> dict:
    def git(*args: str) -> str:
        return subprocess.check_output(["git", "-C", str(ROOT), *args], text=True).strip()

    return {
        "checkout_commit": git("rev-parse", "HEAD"),
        "checkout_dirty": bool(git("status", "--porcelain")),
        "python": platform.python_version(),
        "platform": platform.platform(),
    }


def prepare_run(work: Path, seed: int, repeats: int) -> None:
    work.mkdir(mode=0o700)
    repos = work / "repos"
    operator = work / "operator"
    operator.mkdir()
    prepare(repos)
    verify(repos)

    prompts = load(HERE / "prompts.json")
    rng = Random(seed)
    blocks = [
        (case, variant, repeat)
        for case in prompts
        for variant in VARIANTS
        for repeat in range(1, repeats + 1)
    ]
    rng.shuffle(blocks)
    runs = []
    for case, variant, repeat in blocks:
        arms = list(ARMS)
        rng.shuffle(arms)
        for arm in arms:
            runs.append({
                "run": f"run-{len(runs) + 1:04d}",
                "case": case,
                "variant": variant,
                "repeat": repeat,
                "arm": arm,
                "repo": f"repos/{variant}",
                "prompts": [f"{prompt}\n\n{ANSWER_INSTRUCTION}" for prompt in prompts[case]],
            })
    write(operator / "plan.json", {
        "seed": seed,
        "repeats": repeats,
        "fixture_sha256": fixture_digests(repos),
        "environment": provenance(),
        "runs": runs,
    })
    print(f"Prepared and verified two fixtures and a {len(runs)}-conversation plan.")


def checked_plan(work: Path) -> dict:
    plan = load(work / "operator" / "plan.json")
    if plan["fixture_sha256"] != fixture_digests(work / "repos"):
        raise ValueError("Fixture files changed since preparation, use a fresh run directory")
    return plan


def positive(value: str) -> int:
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError("must be positive")
    return number


def current_prompt(work: Path, plan: dict, run_id: str, turn: int) -> str:
    """Replay only this arm's prior chat, with no rubric or other answers."""
    from grading import read_rows

    run = next((item for item in plan["runs"] if item["run"] == run_id), None)
    if run is None or not 1 <= turn <= len(run["prompts"]):
        raise ValueError("Unknown run or turn")
    if turn == 1:
        return run["prompts"][0]
    rows = read_rows(work / "operator" / "answers.jsonl", "run")
    transcript = []
    for earlier in range(1, turn):
        row = rows.get((run_id, earlier))
        if not row or row["status"] != "ok" or not row.get("answer"):
            raise ValueError("Record successful earlier turns before rendering a follow-up")
        transcript.append({"user": run["prompts"][earlier - 1], "assistant": row["answer"]})
    return (
        "Prior conversation for context:\n"
        + json.dumps(transcript, ensure_ascii=False, indent=2)
        + "\n\nCurrent question:\n"
        + run["prompts"][turn - 1]
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("prepare", "probe", "prompt", "blind", "score"):
        command = commands.add_parser(name)
        command.add_argument("work", type=Path, help="private output directory outside the checkout")
        if name in {"prepare", "probe"}:
            command.add_argument("--seed", type=int, default=61917)
            command.add_argument("--repeats", type=positive, default=3)
        if name == "probe":
            command.add_argument(
                "--resources", type=Path, required=True, help="staged resources with Neo4j and Java"
            )
        if name == "prompt":
            command.add_argument("run_id")
            command.add_argument("turn", type=positive)

    args = parser.parse_args()
    work = args.work.resolve()
    if work.is_relative_to(ROOT) or (work.exists() and work.stat().st_mode & 0o077):
        parser.error("Use a private directory outside the checkout")
    if args.command == "prepare":
        prepare_run(work, args.seed, args.repeats)
        return

    plan = checked_plan(work)
    if args.command == "prompt":
        print(current_prompt(work, plan, args.run_id, args.turn))
    elif args.command == "probe":
        from probes import run_probes

        destination = work / "operator" / "probes.json"
        if destination.exists():
            raise FileExistsError("Use a fresh run directory to repeat an existing probe run")
        verify(work / "repos")
        result = asyncio.run(
            run_probes(work / "repos", args.resources.resolve(), args.seed, args.repeats)
        )
        result.update(environment=provenance(), fixture_sha256=plan["fixture_sha256"])
        write(destination, result)
        print(json.dumps(result["summary"], indent=2))
    else:
        from grading import make_packet, score

        if args.command == "blind":
            make_packet(work, plan)
        else:
            score(work, plan)


if __name__ == "__main__":
    main()
