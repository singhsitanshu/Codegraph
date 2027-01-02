"""Exercise source behavior using Python, independently of CodeGraph or grep."""

import subprocess
import sys
from pathlib import Path

from fixture import VARIANTS


# Only supplied to the verification subprocess, never written into a repository
# given to an answering model. Each variant imports in a fresh interpreter.
CHECKS = """
import sys

from freight import api, intake, manifest, replay
from freight.queueing import Queue
from freight import receipt


def observe(call, *args):
    steps = []

    def profile(frame, event, _):
        module = frame.f_globals.get("__name__", "")
        if event == "call" and module.startswith("freight."):
            steps.append((module.removeprefix("freight."), frame.f_code.co_name))

    sys.setprofile(profile)
    try:
        return call(*args), steps
    finally:
        sys.setprofile(None)

journal = []
assert intake.accept({"id": "draft", "draft": True}, journal) is None
assert journal == [("audit", "draft")]
result, calls = observe(intake.accept, {"id": "accepted", "draft": False}, journal)
writer = getattr(receipt, "record", None) or receipt.record_dispatch_receipt
assert result == "accepted"
assert calls == [("intake", "accept"), ("audit", "record"), ("receipt", writer.__name__)]
assert journal[-2:] == [("audit", "accepted"), ("receipt", "accepted")]
assert replay.repair([
    {"id": "A", "missing": False},
    {"id": "B", "missing": True},
    {"id": "C", "missing": False},
], journal) == ["B"]
assert journal == [
    ("audit", "draft"), ("audit", "accepted"), ("receipt", "accepted"), ("receipt", "B"),
]

queue = Queue()
archive = []
assert manifest.schedule({"id": "dry", "dry_run": True}, queue, archive) == {
    "would_seal": "dry"
}
assert not queue.pending
queue.drain()
assert archive == []
for key in ("A", "B"):
    assert manifest.schedule({"id": key, "dry_run": False}, queue, archive) == {"queued": key}
    handler, args = queue.pending[-1]
    assert handler.__module__ == "freight.archive" and handler.__name__ == "seal_manifest"
    assert args == ({"id": key, "dry_run": False}, archive)
assert archive == []
queue.drain()
assert archive == [("sealed", "A"), ("sealed", "B")] and not queue.pending

ledger = []
prefix = [("api", "post"), ("service", "stage"), ("policy", "allocate"), ("routing", "choose")]
result, calls = observe(api.post, {"id": "C", "chilled": True, "busy": False}, ledger)
assert result == "stored" and calls == prefix + [("depots", "cold"), ("storage", "save")]
assert ledger == [("C", "ice")]
assert observe(api.post, {"id": "D", "chilled": True, "busy": True}, ledger) == ("retry", prefix)
assert observe(api.post, {}, ledger) == ("rejected", [("api", "post")])
assert ledger == [("C", "ice")]
assert api.post({"id": "R", "chilled": False, "busy": False}, ledger) == "stored"
assert ledger == [("C", "ice"), ("R", "ambient")]
"""


def verify(repos: Path) -> None:
    for variant in VARIANTS:
        subprocess.run(
            [sys.executable, "-E", "-B", "-c", CHECKS],
            cwd=repos / variant,
            check=True,
        )
