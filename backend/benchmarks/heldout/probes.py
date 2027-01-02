"""Measure live tool retrieval with predeclared calls and independently listed source files."""

import asyncio
import os
import re
import subprocess
from pathlib import Path
from statistics import median
from tempfile import TemporaryDirectory
from time import perf_counter

from fixture import VARIANTS


PATH = re.compile(r"(?<![\w./-])(?:\./)?((?:[\w-]+/)+[\w-]+\.py)(?![\w./-])")


async def run_probes(repos: Path, resources: Path, seed: int, repeats: int) -> dict:
    # Set these before importing any backend modules or loading backend/.env.
    os.environ.update(
        SETTINGS_ENV_FILE="",
        ENABLE_PAID_API="false",
        ENABLE_LOCAL_EMBEDDINGS="false",
        ANTHROPIC_API_KEY="",
        OPENAI_API_KEY="",
    )
    from random import Random

    from langsmith import tracing_context

    from app.agent.graph import build_agent_tools
    from app.agent.source_reading import SourceReading
    from app.config import settings
    from app.database.driver import close_neo4j_driver
    from app.graph.schema import initialize_database
    from desktop_neo4j import start
    from ingest_local_repo import ingest_local_repository

    rng = Random(seed)
    observations = []
    indexing = {}
    with TemporaryDirectory(prefix="cg-heldout-db-") as data:
        server = await asyncio.to_thread(start, resources, Path(data))
        try:
            settings.NEO4J_URI = server.uri
            settings.NEO4J_USER = server.user
            settings.NEO4J_PASSWORD = server.password
            await initialize_database()
            for variant in VARIANTS:
                repo = repos / variant
                started = perf_counter()
                indexed = await ingest_local_repository(repo, f"heldout/{variant}")
                indexing[variant] = {"files": indexed, "seconds": perf_counter() - started}

            blocks = [
                (variant, repeat, spec)
                for variant in VARIANTS
                for repeat in range(1, repeats + 1)
                for spec in specs(variant)
            ]
            rng.shuffle(blocks)
            for variant, repeat, spec in blocks:
                repo = repos / variant
                files = {path.relative_to(repo).as_posix() for path in repo.rglob("*.py")}
                arms = ["codegraph", "ripgrep"]
                rng.shuffle(arms)
                for arm in arms:
                    started = perf_counter()
                    if arm == "codegraph":
                        tools = {
                            tool.name: tool
                            for tool in build_agent_tools(f"heldout/{variant}", SourceReading())
                        }
                        results = []
                        for tool_name, arguments, _ in spec["calls"]:
                            with tracing_context(enabled=False, parent=False):
                                results.append(await tools[tool_name].ainvoke(arguments))
                    else:
                        results = [
                            grep(repo, term, arguments.get("path", "."))
                            for _, arguments, term in spec["calls"]
                        ]
                    elapsed = perf_counter() - started
                    observations.append(observe(spec, results, files, variant, repeat, arm, elapsed))
        finally:
            try:
                await close_neo4j_driver()
            finally:
                await asyncio.to_thread(server.stop)

    return {
        "seed": seed,
        "repeats": repeats,
        "ripgrep_version": subprocess.check_output(["rg", "--version"], text=True).splitlines()[0],
        "indexing": indexing,
        "observations": observations,
        "summary": summarize(observations),
    }


def specs(variant: str) -> list[dict]:
    receipt = "record" if variant == "hard" else "record_dispatch_receipt"
    callback = "callback" if variant == "hard" else "seal_manifest"

    def search(term: str, path: str | None = None, *, exact: bool = False) -> tuple:
        arguments = {"queries": [f'"{term}"' if exact else term]}
        if path:
            arguments["path"] = path
        return "search_code", arguments, term

    def relation(kind: str, term: str) -> tuple:
        return "relations", {"kind": kind, "target": term}, term.rsplit(".", 1)[-1]

    receipt_paths = ["freight/intake.py", "freight/receipt.py", "freight/replay.py"]
    return [
        {"id": "receipt-search", "calls": [search(receipt)], "want": receipt_paths},
        {"id": "receipt-callers", "calls": [relation("callers", receipt)], "want": receipt_paths},
        {
            "id": "manifest-writer",
            "calls": [search("seal_manifest", exact=True)],
            "want": ["freight/archive.py", "freight/manifest.py"],
        },
        {
            "id": "manifest-argument",
            "calls": [search(callback, "freight/manifest.py", exact=True)],
            "want": ["freight/manifest.py"],
            "line": f"{callback},",
        },
        {
            "id": "manifest-queue",
            "calls": [relation("callees", "schedule"), relation("callees", "Queue.drain")],
            "want": ["freight/manifest.py", "freight/queueing.py"],
        },
        {
            "id": "depot-dispatch",
            "calls": [relation("callees", "allocate"), relation("callees", "choose")],
            "want": ["freight/policy.py", "freight/routing.py", "freight/depots.py"],
        },
        {
            "id": "depot-busy",
            "calls": [search("DepotBusy", exact=True)],
            "want": ["freight/routing.py", "freight/service.py"],
        },
    ]


def grep(repo: Path, term: str, path: str) -> str:
    run = subprocess.run(
        [
            "rg", "--no-config", "--sort", "path", "--color", "never", "--line-number",
            "--with-filename", "--fixed-strings", "--word-regexp", "--glob", "*.py",
            "--", term, path,
        ],
        cwd=repo,
        capture_output=True,
        text=True,
        check=False,
    )
    if run.returncode not in (0, 1):
        raise RuntimeError("ripgrep could not search the fixture")
    return run.stdout


def observe(
    spec: dict,
    results: list[str],
    files: set[str],
    variant: str,
    repeat: int,
    arm: str,
    elapsed: float,
) -> dict:
    text = "\n".join(results)
    expected = set(spec["want"])
    if not expected <= files:
        raise ValueError(f"Unknown oracle paths for {spec['id']}")
    mentioned = set(PATH.findall(text)) & files
    result = {
        "probe": spec["id"],
        "variant": variant,
        "repeat": repeat,
        "arm": arm,
        "expected_files": len(expected),
        "expected_files_mentioned": len(mentioned & expected),
        "other_files_mentioned": len(mentioned - expected),
        "tool_calls": len(results),
        "returned_bytes": sum(len(value.encode("utf-8")) for value in results),
        "seconds": elapsed,
    }
    if "line" in spec:
        # Accept an rg path:line prefix or a CodeGraph source line, with an
        # optional line-number gutter. A related-file mention alone cannot pass.
        prefix = r"(?:(?:[^:\n]+\.py:)?\d+\s*[:|]\s*)?"
        pattern = rf"(?m)^[ \t]*{prefix}{re.escape(spec['line'])}[ \t]*$"
        result["standalone_argument_shown"] = bool(re.search(pattern, text))
    return result


def summarize(observations: list[dict]) -> dict:
    report = {}
    for variant in VARIANTS:
        report[variant] = {}
        for arm in ("codegraph", "ripgrep"):
            rows = [
                row for row in observations if row["variant"] == variant and row["arm"] == arm
            ]
            report[variant][arm] = {
                "observations": len(rows),
                "expected_files_mentioned": sum(row["expected_files_mentioned"] for row in rows),
                "expected_files": sum(row["expected_files"] for row in rows),
                "other_file_mentions": sum(row["other_files_mentioned"] for row in rows),
                "median_returned_bytes": median(row["returned_bytes"] for row in rows),
                "median_ms": round(1000 * median(row["seconds"] for row in rows), 2),
                "tool_calls": sum(row["tool_calls"] for row in rows),
                "standalone_argument_shown": sum(
                    row.get("standalone_argument_shown", False) for row in rows
                ),
                "standalone_argument_probes": sum("standalone_argument_shown" in row for row in rows),
            }
    return report
