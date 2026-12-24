"""The command line end to end on real repositories, and how results are rendered."""

import json
import re
import subprocess
import sys
from pathlib import Path

import pytest

from app.guardrails import cli, report
from app.guardrails.model import CheckResult, ImportEdge, Rule, RuleSet, Violation
from app.guardrails.rules import load_ruleset

RULES = """version: 1
modules:
  models: ["shop/models/**"]
  services: ["shop/services/**"]
rules:
  - id: models-below-services
    from: [models]
    to: [services]
    reason: Models know nothing of services.
"""
RULES_PATH = ".codegraph/architecture.yml"


class Repo:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.git("init", "-q", "-b", "main")

    def git(self, *args: str) -> str:
        identity = ("-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false")
        done = subprocess.run(
            ["git", *identity, *args], cwd=self.path, check=True, capture_output=True, text=True
        )
        return done.stdout.strip()

    def commit(self, files: dict[str, str | None]) -> str:
        for name, text in files.items():
            path = self.path / name
            if text is None:
                path.unlink()
            else:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(text)
        self.git("add", "-A")
        self.git("commit", "-q", "--allow-empty", "-m", "change")
        return self.git("rev-parse", "HEAD")


@pytest.fixture
def repo(tmp_path: Path) -> Repo:
    made = Repo(tmp_path)
    files = {f"shop/{d}/__init__.py": "" for d in (".", "models", "services")}
    files |= {f"shop/models/m{i}.py": "X = 1\n" for i in range(4)}
    files |= {f"shop/services/s{i}.py": f"from shop.models import m{i % 4}\n" for i in range(12)}
    made.commit(files)
    return made


def run(repo: Repo, command: str, *args: str) -> int:
    return cli.main([command, "--repo", str(repo.path), *args])


def test_new_violation_fails_with_an_explanation(repo: Repo, capsys: pytest.CaptureFixture[str]) -> None:
    base = repo.commit({RULES_PATH: RULES})
    repo.commit({"shop/models/m0.py": "X = 1\nfrom shop.services import s1\n"})
    assert run(repo, "check", "--base", base) == 1
    out = capsys.readouterr().out
    for expected in (
        "FAIL: 1 new import crosses a boundary",
        "Rule: models-below-services",
        "Why: Models know nothing of services.",
        "At shop/models/m0.py:2",
        "from shop.services import s1",
        "services may import models, not the other way round.",
        "What to do:",
    ):
        assert expected in out
    # The next change is not blamed for it.
    repo.commit({"shop/models/m1.py": "X = 2\n"})
    assert run(repo, "check", "--base", "HEAD~1") == 0
    out = capsys.readouterr().out
    assert "PASS" in out and "already crossed a boundary before this change" in out


def test_check_uses_the_merge_base(repo: Repo) -> None:
    repo.commit({RULES_PATH: RULES, "shop/models/m0.py": "from shop.services import s1\n"})
    repo.git("checkout", "-q", "-b", "feature")
    repo.commit({"shop/models/m1.py": "X = 2\n"})
    repo.git("checkout", "-q", "main")
    repo.commit({"shop/models/m0.py": "X = 1\n"})  # fixed on main only
    assert run(repo, "check", "--base", "main", "--head", "feature") == 0


def test_loosening_the_rules_is_reported(repo: Repo, capsys: pytest.CaptureFixture[str]) -> None:
    base = repo.commit({RULES_PATH: RULES})
    loosened = RULES + '    except: [{from: "shop/models/m0.py", to: "shop/services/**"}]\n'
    repo.commit({RULES_PATH: loosened, "shop/models/m0.py": "from shop.services import s1\n"})
    assert run(repo, "check", "--base", base) == 0
    out = capsys.readouterr().out
    assert out.startswith("WARNING: This change edits the architecture rules")
    assert "rules edited: models-below-services" in out
    assert run(repo, "check", "--base", base, "--format", "json") == 0
    assert json.loads(capsys.readouterr().out)["warnings"]


def test_cannot_check_is_never_a_pass(repo: Repo, capsys: pytest.CaptureFixture[str]) -> None:
    def refused(expected: str, *args: str) -> None:
        assert run(repo, "check", *(args or ("--base", "HEAD~1"))) == 2
        captured = capsys.readouterr()
        assert expected in captured.err and captured.out == ""

    refused("not found. Create one", "--base", "HEAD")
    repo.commit({RULES_PATH: RULES})
    refused("unknown revision", "--base", "nope")
    refused("No such file", "--base", "HEAD", "--rules-file", "/nonexistent.yml")
    repo.commit({RULES_PATH: None})
    refused("exists on the base but not on the head")
    repo.commit({RULES_PATH: RULES.replace("to: [services]", "to: [nope]")})
    refused("unknown module 'nope'")
    repo.commit({RULES_PATH: RULES.split("rules:")[0] + "rules: []\n"})
    refused("no confirmed rule")
    repo.commit({RULES_PATH: RULES.replace("shop/", "gone/")})
    refused("matched nothing")


def test_module_that_stopped_matching_is_reported(repo: Repo, capsys: pytest.CaptureFixture[str]) -> None:
    web = RULES.replace("rules:\n", '  web: ["shop/web/**"]\nrules:\n  - {id: w, from: [models], to: [web]}\n')
    base = repo.commit({RULES_PATH: web, "shop/web/__init__.py": "X = 1\n"})
    repo.commit({"shop/web/__init__.py": None})
    assert run(repo, "check", "--base", base) == 0
    assert "Module web matches no checked source file" in capsys.readouterr().out


def test_unexpected_errors_exit_2(repo: Repo, monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(*args: object, **kwargs: object) -> None:
        raise ZeroDivisionError

    base = repo.commit({RULES_PATH: RULES})
    monkeypatch.setattr(cli, "check", boom)
    assert run(repo, "check", "--base", base) == 2


def test_rules_file_on_disk(repo: Repo, tmp_path_factory: pytest.TempPathFactory) -> None:
    rules = tmp_path_factory.mktemp("rules") / "r.yml"
    rules.write_text(RULES)
    repo.commit({"shop/models/m0.py": "from shop.services import s1\n"})
    assert run(repo, "check", "--base", "HEAD~1", "--rules-file", str(rules)) == 1


def test_suggest_writes_only_unconfirmed_rules(repo: Repo, capsys: pytest.CaptureFixture[str]) -> None:
    for i in range(3):
        repo.commit({"notes.txt": str(i)})
    target = repo.path / RULES_PATH
    assert run(repo, "suggest", "--history", "2", "--write", str(target)) == 0
    assert "Held in all 2 earlier snapshots." in capsys.readouterr().out
    text = target.read_text()
    assert load_ruleset(text).rules == ()
    confirmed = load_ruleset(re.sub(r"(?m)^  # ", "  ", text))
    assert [(r.sources, r.targets) for r in confirmed.rules] == [(("models",), ("services",))]
    # An unconfirmed file must not look like protection.
    repo.commit({"notes.txt": "x"})
    assert run(repo, "check", "--base", "HEAD") == 2
    # Never overwrite what a person may have edited.
    assert run(repo, "suggest", "--write", str(target)) == 2
    assert target.read_text() == text


def test_suggest_json(repo: Repo, capsys: pytest.CaptureFixture[str]) -> None:
    assert run(repo, "suggest", "--history", "0", "--format", "json") == 0
    (found,) = json.loads(capsys.readouterr().out)["suggestions"]
    assert (found["from"], found["to"], found["supporting_files"]) == (["models"], ["services"], 12)


def test_module_entry_point() -> None:
    root = Path(__file__).parents[2]
    done = subprocess.run([sys.executable, "-m", "app.guardrails", "check"], cwd=root, capture_output=True)
    assert done.returncode == 2  # --base is required


# -- rendering ------------------------------------------------------------


def _result(statement: str = "import b", path: str = "a/x.py") -> CheckResult:
    violation = Violation("r", ImportEdge(path, "b/y.py", 7, statement), "a", "b")
    return CheckResult((violation,), (), (), 2)


def _ruleset(*rules: Rule, reason: str = "") -> RuleSet:
    return RuleSet({"a": ("a/**",), "b": ("b/**",)}, rules or (Rule("r", ("a",), ("b",), reason),))


def test_markdown_neutralises_repository_text() -> None:
    result = _result("import `b` | @team\n# heading", "a/`x`.py")
    out = report.check_markdown(result, _ruleset(reason="Ask @team\n# <b>now</b> [x](http://e) | #12"))
    assert "`` import `b` | @team # heading ``" in out
    assert "`` a/`x`.py:7 ``" in out
    assert "\n# " not in out and "<b>" not in out.replace("\\<b\\>", "")
    why = next(line for line in out.splitlines() if line.startswith("Why:"))
    assert "@team" not in why and "#12" not in why and "\\|" in why


def test_text_cannot_drive_the_terminal_or_ci() -> None:
    out = report.check_text(_result("\x1b[31mred\r\n::error::x"), _ruleset(reason="\n::set-output::"))
    assert "\x1b" not in out
    assert not any(line.lstrip().startswith("::") for line in out.splitlines())


def test_undecodable_paths_can_be_printed() -> None:
    result = _result(path="a/\udcff.py")
    for render in (report.check_text, report.check_markdown, report.check_json):
        render(result, _ruleset()).encode("utf-8")


def test_unresolved_imports_are_always_mentioned() -> None:
    clean = CheckResult((), (), (), 1)
    for render in (report.check_text, report.check_markdown):
        assert "1 import in changed files could not be resolved" in render(clean, _ruleset())
    assert json.loads(report.check_json(clean, _ruleset()))["unresolved_in_changed_files"] == 1


def test_allowed_direction_respects_the_other_rules() -> None:
    both = _ruleset(Rule("r", ("a",), ("b",)), Rule("q", ("b",), ("a",)))
    assert "neither a nor b may import the other" in report.check_text(_result(), both)


def test_long_results_are_shortened_for_people_only() -> None:
    violations = tuple(
        Violation("r", ImportEdge(f"a/{i:04}.py", "b/y.py", 1, "import b" * 40), "a", "b") for i in range(900)
    )
    result = CheckResult(violations, ())
    markdown = report.check_markdown(result, _ruleset())
    assert "900 new imports" in markdown and "and 860 more" in markdown and len(markdown) < 65_000
    assert len(json.loads(report.check_json(result, _ruleset()))["introduced"]) == 900
