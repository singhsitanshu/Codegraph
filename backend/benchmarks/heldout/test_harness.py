"""Regression checks for the benchmark's path accounting and blinded handoff."""

import json
import tempfile
import unittest
from pathlib import Path

from fixture import HERE
from grading import make_packet, score
from probes import observe
from run import checked_plan, current_prompt, load, prepare_run


class HarnessTest(unittest.TestCase):
    def test_observe_counts_rg_paths_and_distinguishes_standalone_source(self) -> None:
        spec = {"id": "example", "want": ["freight/manifest.py"], "line": "callback,"}
        source = "./freight/manifest.py:10:        callback,\n./addons/station.py:3:def callback("
        paths = {"freight/manifest.py", "addons/station.py"}
        result = observe(spec, [source], paths, "hard", 1, "ripgrep", 0.1)
        self.assertEqual(result["expected_files_mentioned"], 1)
        self.assertEqual(result["other_files_mentioned"], 1)
        self.assertTrue(result["standalone_argument_shown"])
        result = observe(
            spec, ["function callback (freight/manifest.py:10)"], paths, "hard", 1, "codegraph", 0.1
        )
        self.assertEqual(result["expected_files_mentioned"], 1)
        self.assertFalse(result["standalone_argument_shown"])

    def test_packet_and_score_keep_paired_failures_and_missing_usage(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            work = Path(temp) / "run"
            prepare_run(work, seed=5, repeats=1)
            plan = checked_plan(work)
            pair = {"case": "receipt-impact", "variant": "hard"}
            rows = []
            for run in plan["runs"]:
                for turn in range(1, len(run["prompts"]) + 1):
                    row = {"run": run["run"], "turn": turn, "status": "unrun"}
                    if all(run[name] == value for name, value in pair.items()):
                        if run["arm"] == "minimal":
                            row["status"] = "timeout" if turn == 1 else "unrun"
                        else:
                            row.update(
                                status="ok",
                                answer=f"Example {turn} with freight/receipt.py:1 and missing.py:5.",
                                metrics={"seconds": 3 if run["arm"] == "codegraph" else 2},
                            )
                    rows.append(row)
            path = work / "operator" / "answers.jsonl"
            path.write_text("\n".join(json.dumps(row) for row in rows[:-1]))
            with self.assertRaisesRegex(ValueError, "every planned turn"):
                make_packet(work, plan)
            path.write_text("\n".join(json.dumps(row) for row in rows))
            chosen = next(
                run for run in plan["runs"] if run["arm"] == "codegraph"
                and all(run[name] == value for name, value in pair.items())
            )
            prompt = current_prompt(work, plan, chosen["run"], 2)
            self.assertIn("Example 1", prompt)
            self.assertNotIn("Example 2", prompt)
            self.assertNotIn(load(HERE / "rubric.json")["receipt-impact"][0][0], prompt)
            make_packet(work, plan)
            packet = load(work / "blind" / "packet.json")
            packet_text = json.dumps(packet)
            for forbidden in ('"arm"', '"metrics"', '"run"', '"repeat"', chosen["run"]):
                self.assertNotIn(forbidden, packet_text)

            grades = [
                {"id": conversation["id"], "turn": turn, "facts": [1] * len(facts),
                 "usefulness": 8, "wrong": 0, "major": 0}
                for group in packet["groups"]
                for conversation in group["conversations"]
                for turn, (answer, facts) in enumerate(
                    zip(conversation["answers"], group["facts"], strict=True), start=1
                )
                if answer is not None
            ]
            (work / "blind" / "grades.jsonl").write_text(
                "\n".join(json.dumps(row) for row in grades)
            )
            path.write_text(path.read_text().replace("Example 1", "Modified 1", 1))
            with self.assertRaisesRegex(ValueError, "changed after blinding"):
                score(work, plan)
            path.write_text("\n".join(json.dumps(row) for row in rows))
            score(work, plan)
            summary = load(work / "operator" / "scores.json")["summary"]["all"]
            self.assertEqual(summary["arms"]["codegraph"]["invalid_citations"], 3)
            self.assertEqual(summary["arms"]["minimal"]["statuses"]["timeout"], 1)
            self.assertEqual(summary["paired"]["plain"]["complete_pairs"], 1)
            self.assertEqual(summary["paired"]["plain"]["planned_pairs"], 6)
            self.assertEqual(
                summary["paired"]["plain"]["codegraph_minus_baseline"]["seconds"],
                {"n": 1, "mean": 3},
            )
            self.assertEqual(
                summary["paired"]["plain"]["codegraph_minus_baseline"]["cost_usd"],
                {"n": 0, "mean": None},
            )
            self.assertEqual(summary["paired"]["minimal"]["complete_pairs"], 0)
