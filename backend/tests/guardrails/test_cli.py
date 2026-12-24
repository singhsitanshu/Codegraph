"""The command line end to end on real repositories, and how results are rendered."""

import json
import re
import subprocess
import sys
from pathlib import Path

import pytest

from app.guardrails import cli, report
from app.guardrails.model import CheckResult, ImportEdge, Mode, Note, NotedImport, Rule
from app.guardrails.rules import load_ruleset
from app.guardrails.graph import GraphBuilder
from app.guardrails.snapshot import GitRepository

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


CROSSING = {"shop/models/m0.py": "X = 1\nfrom shop.services import s1\n"}
BLOCKING = RULES + "    mode: block\n"


def checked(repo: Repo, capsys: pytest.CaptureFixture[str], *args: str) -> tuple[int, dict]:
    code = run(repo, "check", "--format", "json", *args)
    return code, json.loads(capsys.readouterr().out)


def test_a_crossing_is_pointed_out_without_failing(repo: Repo, capsys: pytest.CaptureFixture[str]) -> None:
    base = repo.commit({RULES_PATH: RULES})
    repo.commit(CROSSING)
    assert run(repo, "check", "--base", base) == 0
    out = capsys.readouterr().out
    for expected in (
        "Architecture: 1 note for the reviewer. The change may be fine as it is.",
        "This adds the first import from `models` to `services`.",
        "At shop/models/m0.py:2",
        "from shop.services import s1",
        "Models know nothing of services.",
        "12 files in `services` import `models`; before this change nothing in `models` imported `services`.",
        "The two now depend on each other.",
        "set `mode: block`",
    ):
        assert expected in out
    assert not re.search("violat|fail", out, re.IGNORECASE)
    # Later crossings are not mentioned.
    repo.commit({"shop/models/m1.py": "from shop.services import s1\n"})
    code, data = checked(repo, capsys, "--base", "HEAD~1")
    assert (code, data["status"], data["comment"], data["existing_crossings"]) == (0, "pass", False, 1)
    assert run(repo, "check", "--base", "HEAD~1", "--format", "markdown") == 0
    assert capsys.readouterr().out == ""


def test_only_a_blocking_rule_fails(repo: Repo, capsys: pytest.CaptureFixture[str]) -> None:
    base = repo.commit({RULES_PATH: BLOCKING})
    repo.commit(CROSSING)
    code, data = checked(repo, capsys, "--base", base)
    assert (code, data["status"], data["notes"][0]["mode"]) == (1, "block", "block")
    # Not even a second time.
    repo.commit({"shop/models/m1.py": "from shop.services import s1\n"})
    code, data = checked(repo, capsys, "--base", "HEAD~1")
    assert (code, data["notes"][0]["first"]) == (1, False)
    run(repo, "check", "--base", "HEAD~1")
    assert "- {from: shop/models/m1.py, to: shop/services/s1.py, reason: '...'}" in capsys.readouterr().out


def test_json_contract(repo: Repo, capsys: pytest.CaptureFixture[str]) -> None:
    base = repo.commit({RULES_PATH: RULES})
    head = repo.commit(CROSSING)
    assert checked(repo, capsys, "--base", base) == (0, {
        "version": 1,
        "status": "advise",
        "comment": True,
        "confirmed": True,
        "rules_checked": 1,
        "base": base,
        "head": head,
        "warnings": [],
        "remarks": [],
        "notes": [{
            "mode": "advise",
            "rule": "models-below-services",
            "reason": "Models know nothing of services.",
            "from": "models",
            "to": "services",
            "summary": "This adds the first import from `models` to `services`.",
            "first": True,
            "tests_did_before": False,
            "evidence": "12 files in `services` import `models`; before this change nothing in "
            "`models` imported `services`. The two now depend on each other.",
            "opposite_files": 12,
            "loop": True,
            "imports": [{
                "path": "shop/models/m0.py",
                "line": 2,
                "statement": "from shop.services import s1",
                "targets": ["shop/services/s1.py"],
                "type_only": False,
                "moved": [],
                "returned": False,
            }],
        }],
        "existing_crossings": 0,
        "removed_crossings": 0,
        "unresolved_in_changed_files": 0,
    })  # fmt: skip


# -- without confirmed rules ----------------------------------------------


def test_without_a_rule_file_it_advises_on_what_the_base_shows(
    repo: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    # Six files at once would drown the pattern in head, but the base still shows it.
    repo.commit({f"shop/models/n{i}.py": "from shop.services import s1\n" for i in range(6)})
    code, data = checked(repo, capsys, "--base", "HEAD~1")
    assert (code, data["status"], data["confirmed"]) == (0, "advise", False)
    assert len(data["notes"][0]["imports"]) == 6
    assert data["notes"][0]["opposite_files"] == 12
    assert run(repo, "check", "--base", "HEAD~1", "--format", "markdown") == 0
    out = capsys.readouterr().out
    assert "Nobody has confirmed" in out and f"suggest --write {RULES_PATH}" in out
    assert "The rule" not in out


def test_a_caller_gets_the_notes_of_the_command_line(repo: Repo) -> None:
    base, head = repo.git("rev-parse", "HEAD"), repo.commit(CROSSING)
    with GitRepository(repo.path) as git:
        builder = GraphBuilder(git)
        result = cli.advise(git, builder, base, head)
        assert [n.first for n in result.notes] == [True]
        assert cli.advise(git, builder, base, head, cli.propose(git, builder, base)) == result


@pytest.mark.parametrize("text", [RULES.split("rules:")[0] + "rules:\n  # - id: x\n", None])
def test_no_confirmed_rule_counts_as_none(
    repo: Repo, capsys: pytest.CaptureFixture[str], text: str | None
) -> None:
    repo.commit({RULES_PATH: text} if text else {})
    repo.commit(CROSSING)
    code, data = checked(repo, capsys, "--base", "HEAD~1")
    assert (code, data["status"], data["confirmed"], data["warnings"]) == (0, "advise", False, [])
    assert run(repo, "check", "--base", "HEAD~1", "--confirmed-only") == 2
    assert capsys.readouterr().out == ""


def test_nothing_to_compare_against_is_not_called_clean(
    repo: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    repo.commit({f"shop/services/s{i}.py": "X = 1\n" for i in range(12)})
    repo.commit(CROSSING)
    code, data = checked(repo, capsys, "--base", "HEAD~1")
    assert (code, data["rules_checked"], data["comment"]) == (0, 0, False)
    run(repo, "check", "--base", "HEAD~1")
    assert "nothing was looked at" in capsys.readouterr().out


@pytest.mark.parametrize("after", [None, BLOCKING.split("rules:")[0] + "rules:\n"])
def test_blocking_rules_cannot_be_removed_quietly(
    repo: Repo, capsys: pytest.CaptureFixture[str], after: str | None
) -> None:
    repo.commit({RULES_PATH: BLOCKING})
    repo.commit({RULES_PATH: after})
    assert run(repo, "check", "--base", "HEAD~1") == 2
    captured = capsys.readouterr()
    assert captured.out == "" and "rules that block (models-below-services)" in captured.err


def test_removing_advisory_rules_is_said_out_loud(repo: Repo, capsys: pytest.CaptureFixture[str]) -> None:
    repo.commit({RULES_PATH: RULES})
    repo.commit({RULES_PATH: None, **CROSSING})
    code, data = checked(repo, capsys, "--base", "HEAD~1")
    assert (code, data["confirmed"], data["comment"]) == (0, False, True)
    assert data["warnings"] == [f"This change removes {RULES_PATH}."]


def test_a_branch_older_than_the_rule_file_uses_the_rules_of_its_target(
    repo: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    repo.git("checkout", "-q", "-b", "feature")
    repo.commit(CROSSING)
    repo.git("checkout", "-q", "main")
    repo.commit({RULES_PATH: BLOCKING})
    code, data = checked(repo, capsys, "--base", "main", "--head", "feature")
    assert (code, data["status"], data["warnings"]) == (1, "block", [])


# -- comparing and edited rules -------------------------------------------


def test_check_uses_the_merge_base(repo: Repo) -> None:
    repo.commit({RULES_PATH: RULES, "shop/models/m0.py": "from shop.services import s1\n"})
    repo.git("checkout", "-q", "-b", "feature")
    repo.commit({"shop/models/m1.py": "X = 2\n"})
    repo.git("checkout", "-q", "main")
    repo.commit({"shop/models/m0.py": "X = 1\n"})  # fixed on main only
    assert run(repo, "check", "--base", "main", "--head", "feature") == 0


@pytest.mark.parametrize(
    "loosened",
    [
        BLOCKING + '    except: [{from: "shop/models/m0.py", to: "shop/services/**"}]\n',
        RULES,  # no longer blocks
        BLOCKING.replace("shop/services/**", "shop/services/s2.py"),
        BLOCKING.replace("models-below-services", "renamed").replace("shop/models/**", "shop/models/m1.py"),
    ],
)
def test_loosening_a_blocking_rule_hides_nothing(
    repo: Repo, capsys: pytest.CaptureFixture[str], loosened: str
) -> None:
    base = repo.commit({RULES_PATH: BLOCKING})
    repo.commit({RULES_PATH: loosened, **CROSSING})
    code, data = checked(repo, capsys, "--base", base)
    assert code == 0 and data["comment"]
    assert data["warnings"][0].startswith("This change edits the architecture rules")
    assert data["warnings"][-1] == (
        "Before this change edited it, the rule models-below-services would have blocked shop/models/m0.py:2."
    )


def test_moving_a_folder_and_its_glob_together_stays_quiet(
    repo: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    repo.commit({RULES_PATH: BLOCKING, **CROSSING})
    (repo.path / "shop/core").mkdir()
    repo.git("mv", "shop/services", "shop/core/services")
    repo.commit(
        {
            RULES_PATH: BLOCKING.replace("shop/services", "shop/core/services"),
            "shop/core/__init__.py": "",
            "shop/models/m0.py": "X = 1\nfrom shop.core.services import s1\n",
        }
    )
    code, data = checked(repo, capsys, "--base", "HEAD~1")
    assert (code, data["status"], data["notes"], data["existing_crossings"]) == (0, "pass", [], 1)


def test_a_repaired_rule_file_is_used(repo: Repo, capsys: pytest.CaptureFixture[str]) -> None:
    (repo.path / ".codegraph").mkdir()
    (repo.path / RULES_PATH).write_bytes(b"\xff\xfe")
    repo.commit({})
    repo.commit({RULES_PATH: RULES})
    code, data = checked(repo, capsys, "--base", "HEAD~1")
    assert code == 0 and "could not be read" in data["warnings"][0]


def test_cannot_check_is_never_a_clean_result(repo: Repo, capsys: pytest.CaptureFixture[str]) -> None:
    def refused(expected: str, *args: str) -> None:
        for style in ("text", "markdown", "json"):
            assert run(repo, "check", "--format", style, *(args or ("--base", "HEAD~1"))) == 2
            captured = capsys.readouterr()
            assert expected in captured.err and captured.out == ""

    repo.commit({RULES_PATH: RULES})
    refused("unknown revision", "--base", "nope")
    refused("No such file", "--base", "HEAD", "--rules-file", "/nonexistent.yml")
    repo.commit({RULES_PATH: RULES.replace("to: [services]", "to: [nope]")})
    refused("unknown module 'nope'")
    repo.commit({RULES_PATH: None})
    refused("its version on the base is broken")
    repo.commit({RULES_PATH: RULES.replace("shop/", "gone/")})
    refused("no rule covers any source file")


def test_module_that_stopped_matching_is_reported(repo: Repo, capsys: pytest.CaptureFixture[str]) -> None:
    web = RULES.replace("rules:\n", '  web: ["shop/web/**"]\nrules:\n  - {id: w, from: [models], to: [web]}\n')
    base = repo.commit({RULES_PATH: web, "shop/web/__init__.py": "X = 1\n"})
    repo.commit({"shop/web/__init__.py": None})
    _, data = checked(repo, capsys, "--base", base)
    assert data["warnings"] == [
        "Module web matches no source file, so its rules do not look at anything. "
        "It matched 1 before this change."
    ]
    # Later changes did not cause it, so it is not worth a comment on each of them.
    repo.commit({"notes.txt": "x"})
    _, data = checked(repo, capsys, "--base", "HEAD~1")
    assert not data["comment"] and "Module web" in data["remarks"][0]


def test_unexpected_errors_exit_2(repo: Repo, monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(*args: object, **kwargs: object) -> None:
        raise ZeroDivisionError

    base = repo.commit({RULES_PATH: RULES})
    monkeypatch.setattr(cli, "check", boom)
    assert run(repo, "check", "--base", base) == 2


def test_rules_file_on_disk(repo: Repo, tmp_path_factory: pytest.TempPathFactory) -> None:
    rules = tmp_path_factory.mktemp("rules") / "r.yml"
    rules.write_text(BLOCKING)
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

HUMAN = (report.check_text, report.check_markdown)
MOVED = (("c/x.py", "a/x.py"),)


def _note(
    statement: str = "import b",
    path: str = "a/x.py",
    *,
    reason: str = "",
    first: bool = True,
    count: int = 1,
    moved: tuple = (),
    returned: bool = False,
    source: str = "a",
    mode: Mode = Mode.ADVISE,
    opposite: int = 0,
    loop: bool = False,
    tests_did: bool = False,
) -> Note:
    imports = tuple(
        NotedImport(ImportEdge(path, "b/y.py", 7 + i, statement), ("b/y.py",), moved, returned)
        for i in range(count)
    )
    return Note(Rule("r", (source,), ("b",), reason, mode=mode), source, "b", imports, first, opposite, loop, tests_did)


def _result(*notes: Note, **kwargs: object) -> CheckResult:
    return CheckResult((), (), notes=notes or (_note(),), **kwargs)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("note", "expected"),
    [
        (_note(), "This adds the first import from `a` to `b`."),
        (_note(count=3), "This adds the first 3 imports from `a` to `b`."),
        (_note(tests_did=True), "This adds the first import from `a` to `b` outside tests."),
        (_note(tests_did=True), "Before this change nothing in `a` except tests imported `b`."),
        (_note(first=False), "This adds an import from `a` to `b`."),
        (_note(source="*"), "This adds the first import of `b` from outside it."),
        (_note(source="*"), "Before this change nothing outside `b` imported it."),
        (_note(first=False, moved=MOVED), "1 existing import from `a` to `b` now crosses a boundary."),
        (_note(), "Before this change nothing in `a` imported `b`."),
        (_note(opposite=1), "1 file in `b` imports `a`; before this change nothing in `a` imported `b`."),
        (_note(first=False, opposite=9), "9 files in `b` import `a`."),
        (_note(loop=True), "The two now depend on each other."),
        (_note(returned=True), "imports this file back, so the two form a loop"),
    ],
)
def test_wording(note: Note, expected: str) -> None:
    for render in HUMAN:
        assert expected in render(_result(note))


def test_a_move_is_explained() -> None:
    result = _result(_note(moved=MOVED, mode=Mode.BLOCK))
    assert "an existing import now crosses because x.py moved from c/x.py to a/x.py" in report.check_text(result)
    assert "`x.py` moved from `c/x.py` to `a/x.py`" in report.check_markdown(result)


def test_markdown_neutralises_repository_text() -> None:
    evil = "Ask @team\n# <b>now</b> [x](http://e) | #12"
    note = _note("import `b` | @team\n# heading", "a/`x`.py", reason=evil, moved=(("c/`@team`", "a/`x`.py"),))
    context = report.Context(warnings=(evil,), rules_path="x`@team`.yml")
    out = report.check_markdown(_result(note), context)
    assert "`` import `b` | @team # heading ``" in out
    assert "`` a/`x`.py:7 ``" in out
    assert "\n# " not in out
    prose = re.sub(r"(`+) .*? \1|`[^`]+`", "", out)
    assert "@team" not in prose and "#12" not in prose and "<b>" not in prose.replace("\\<b\\>", "")


def test_text_cannot_drive_the_terminal_or_ci() -> None:
    evil = "\x1b[31mred\r\n::error::x"
    context = report.Context(warnings=(evil,), remarks=(evil,))
    out = report.check_text(_result(_note(evil, evil, reason=evil, moved=((evil, evil),))), context)
    assert "\x1b" not in out
    assert not any(line.lstrip().startswith("::") for line in out.splitlines())


def test_undecodable_paths_can_be_printed() -> None:
    result = _result(_note(path="a/\udcff.py"))
    for render in (*HUMAN, report.check_json):
        render(result).encode("utf-8")


def test_unresolved_imports_are_mentioned() -> None:
    result = _result(unresolved_in_changed_files=1)
    for render in HUMAN:
        assert "1 import in changed files could not be resolved" in render(result)
    # Not worth a comment by themselves.
    alone = CheckResult((), (), unresolved_in_changed_files=1)
    assert "could not be resolved" in report.check_text(alone) and report.check_markdown(alone) == ""


def test_long_results_are_shortened_for_people_only() -> None:
    result = _result(_note(count=900))
    markdown = report.check_markdown(result)
    assert "the first 900 imports" in markdown and "and 897 more" in markdown
    assert len(json.loads(report.check_json(result))["notes"][0]["imports"]) == 900


def test_markdown_fits_a_github_comment() -> None:
    long = "`*@" * 5000
    note = _note(long, long, reason=long, count=99, moved=((long, long), (long, long)))
    context = report.Context(warnings=(long,) * 99, rules_path=long)
    out = report.check_markdown(CheckResult((), (), notes=(note,) * 99), context)
    assert "more notes. The JSON output lists all of them." in out
    assert len(out) < 65_536
