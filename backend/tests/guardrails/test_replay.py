from __future__ import annotations

import json
from pathlib import Path

import yaml

from benchmarks.guardrails import replay
from tests.guardrails.test_graph import ToyAdapter
from tests.guardrails.test_snapshot import commit, git, init

_RULESET = {
    "version": 1,
    "modules": {"core": ["core/**"], "web": ["web/**"]},
    "rules": [{"id": "core-not-web", "from": ["core"], "to": ["web"], "reason": "Core is below web."}],
}


def _history(tmp_path: Path) -> tuple[Path, dict[str, str]]:
    repo = init(tmp_path / "repo")
    sha = {"base": commit(repo, {"core/a.toy": "ext x\n", "web/h.toy": "import core/a\n", "README": "r"}, "base")}
    sha["doc"] = commit(repo, {"README": "docs only"}, "docs")
    sha["bad"] = commit(repo, {"core/a.toy": "import web/h\n"}, "core reaches web")
    sha["same"] = commit(repo, {"core/b.toy": "import web/h\nimport web/h\n"}, "again")
    git(repo, "checkout", "-q", "-b", "feature", sha["same"])
    sha["feat"] = commit(repo, {"core/c.toy": "import web/h\n"}, "feature work")
    git(repo, "checkout", "-q", "main")
    sha["pad"] = commit(repo, {"README": "pad"}, "pad")
    git(repo, "merge", "-q", "--no-ff", "-m", "Merge feature", "feature")
    sha["merge"] = git(repo, "rev-parse", "HEAD")
    git(repo, "mv", "web/h.toy", "web/home.toy")
    sha["rename"] = commit(repo, {"core/a.toy": "import web/home\n", "core/b.toy": None}, "rename target, drop b")
    sha["fix"] = commit(repo, {"core/a.toy": "ext y\n", "core/c.toy": None}, "remove the edges")
    return repo, sha


def _spec(sha: dict[str, str], **extra: object) -> dict:
    return {
        "name": "acme/widgets", "url": "https://github.com/acme/widgets/", "split": "dev",
        "language": "toy", "replay": {"since": sha["base"], "until": sha["fix"]},
        "phases": [{"start": sha["base"], "ruleset": _RULESET}], **extra,
    }


def _run(repo: Path, spec: dict, out: Path, **kw: object) -> dict:
    return replay.run(repo, spec, out, adapters=[ToyAdapter()], progress=False, **kw)  # type: ignore[arg-type]


def _events(out: Path) -> list[dict]:
    return [json.loads(line) for line in (out / "events.jsonl").read_text().splitlines()]


def test_replay_events_survival_and_summary(tmp_path: Path) -> None:
    repo, sha = _history(tmp_path)
    summary = _run(repo, _spec(sha), tmp_path / "out")
    events = _events(tmp_path / "out")

    assert [e["commit"] for e in events] == [sha["bad"], sha["same"], sha["merge"]]
    bad = events[0]
    assert bad["rule_id"] == "core-not-web" and bad["reason"] == "Core is below web."
    assert bad["url"] == f"https://github.com/acme/widgets/commit/{sha['bad']}"
    assert bad["subject"] == "core reaches web" and bad["date"]
    assert bad["id"] == replay.event_id("acme/widgets", sha["bad"], "core-not-web")
    (violation,) = bad["violations"]
    assert (violation["source"], violation["line"], violation["target"]) == ("core/a.toy", 1, "web/h.toy")
    assert violation["statement"] == "import web/h"
    # Followed across the rename of its target, and gone when the fix removed it.
    assert violation["survived_until"] is False and violation["disappeared_at"] == sha["fix"]
    # core/b.toy's edge vanished with the file, one commit earlier.
    assert events[1]["violations"][0]["disappeared_at"] == sha["rename"]
    # The merge is judged by its first-parent diff: what the feature brought in.
    assert [v["source"] for v in events[2]["violations"]] == ["core/c.toy"]

    assert summary["changes_in_range"] == 7 and summary["source_touching_changes"] == 5
    assert summary["events"] == 3 and summary["violations"] == 3
    assert summary["violations_existing_at_start"] == 0
    assert summary["unresolved_share"] == 0.0


def test_output_is_deterministic_and_sample_orders_by_hash(tmp_path: Path) -> None:
    repo, sha = _history(tmp_path)
    first = _run(repo, _spec(sha), tmp_path / "one", sample=2)
    second = _run(repo, _spec(sha), tmp_path / "two", sample=2)
    for name in ("events.jsonl", "sample.jsonl"):
        assert (tmp_path / "one" / name).read_bytes() == (tmp_path / "two" / name).read_bytes()
    first.pop("elapsed_seconds"), second.pop("elapsed_seconds")
    assert first == second
    picked = [e["id"] for e in _events_from(tmp_path / "one" / "sample.jsonl")]
    ranked = replay.sample_events(_events(tmp_path / "one"), 2)
    assert picked == [e["id"] for e in ranked] and len(picked) == 2


def _events_from(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text().splitlines()]


def test_phases_and_existing_debt_and_max_commits(tmp_path: Path) -> None:
    repo, sha = _history(tmp_path)
    lax = {**_RULESET, "rules": []}
    spec = _spec(sha)
    spec["phases"] = [
        {"start": sha["base"], "ruleset": lax},
        {"start": sha["merge"], "ruleset": _RULESET},
    ]
    _run(repo, spec, tmp_path / "out")
    assert [e["commit"] for e in _events(tmp_path / "out")] == [sha["merge"]]

    spec = _spec(sha)
    spec["replay"] = {"since": sha["bad"], "until": sha["fix"]}
    summary = _run(repo, spec, tmp_path / "debt", max_commits=2)
    assert summary["violations_existing_at_start"] == 1
    assert summary["changes_in_range"] == 5 and summary["changes_replayed"] == 2
    assert summary["replayed_until"] != sha["fix"]


def test_old_crossings_stay_old_when_a_phase_moves_the_globs(tmp_path: Path) -> None:
    repo = init(tmp_path / "repo")
    since = commit(repo, {"core/a.toy": "import web/h\n", "web/h.toy": "ext x\n"}, "base")
    commit(repo, {"README": "x"}, "docs")
    git(repo, "mv", "web", "site")
    moved = commit(repo, {"core/a.toy": "import site/h\n"}, "move web to site")
    after = {**_RULESET, "modules": {"core": ["core/**"], "web": ["site/**"]}}
    spec = {
        "name": "x", "replay": {"since": since, "until": moved},
        "phases": [{"start": since, "ruleset": _RULESET}, {"start": moved, "ruleset": after}],
    }  # fmt: skip
    assert _run(repo, spec, tmp_path / "out")["events"] == 0


def test_cli_runs_and_reports_errors(tmp_path: Path, capsys) -> None:
    repo, sha = _history(tmp_path)
    spec_path = tmp_path / "spec.yml"
    spec = _spec(sha)
    spec["replay"]["until"] = "no-such-ref"
    spec_path.write_text(yaml.safe_dump(spec))
    code = replay.main(["--repo", str(repo), "--spec", str(spec_path), "--out", str(tmp_path / "o")])
    assert code == 2 and "unknown revision" in capsys.readouterr().err
