from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from app.guardrails.snapshot import GitError, GitRepository

_ENV = {
    "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com",
    "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com",
    "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull,
}


def git(path: Path, *args: str) -> str:
    done = subprocess.run(
        ["git", "-c", "commit.gpgsign=false", "-c", "protocol.file.allow=always", "-C", str(path), *args],
        capture_output=True, text=True, check=True, env={**os.environ, **_ENV},
    )
    return done.stdout.strip()


def init(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    git(path, "init", "-q", "-b", "main")
    return path


def commit(path: Path, files: dict[str, str | None], message: str = "c") -> str:
    for name, text in files.items():
        target = path / name
        if text is None:
            target.unlink()
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
    git(path, "add", "-A")
    git(path, "commit", "-q", "--allow-empty", "-m", message)
    return git(path, "rev-parse", "HEAD")


def test_tree_blobs_unicode_spaces_and_skipped_entries(tmp_path: Path) -> None:
    repo = init(tmp_path / "r")
    commit(repo, {"a b/c d.py": "x = 1\n", "ünï/ö.go": "package p\n", "plain.txt": "hi"})
    (repo / "link.py").symlink_to("plain.txt")
    git(repo, "add", "link.py")
    git(repo, "update-index", "--add", "--cacheinfo", f"160000,{'1' * 40},sub")
    head = commit(repo, {})
    with GitRepository(repo) as g:
        tree = g.tree(head)
        assert set(tree) == {"a b/c d.py", "ünï/ö.go", "plain.txt"}
        assert g.read_blob(tree["a b/c d.py"]) == b"x = 1\n"
        assert g.read_blob(tree["ünï/ö.go"]) == b"package p\n"
        assert g.read_blob(tree["plain.txt"]) == b"hi"  # persistent process serves many reads


def test_renames_and_changed(tmp_path: Path) -> None:
    repo = init(tmp_path / "r")
    body = "".join(f"line {i}\n" for i in range(40))
    base = commit(repo, {"old name.py": body, "keep.py": "k\n", "gone.py": "g\n"})
    (repo / "new").mkdir()
    git(repo, "mv", "old name.py", "new/ü.py")
    head = commit(repo, {"gone.py": None, "added.py": "a\n"})
    with GitRepository(repo) as g:
        assert g.renames(base, head) == {"old name.py": "new/ü.py"}
        changed = g.changed(base, head)
        assert changed["gone.py"] is None
        assert changed["added.py"] == g.tree(head)["added.py"]
        assert changed["old name.py"] is None and "new/ü.py" in changed


def test_first_parent_skips_side_branch_and_merge_base(tmp_path: Path) -> None:
    repo = init(tmp_path / "r")
    root = commit(repo, {"a": "1"})
    git(repo, "checkout", "-q", "-b", "side")
    side = commit(repo, {"b": "1"})
    git(repo, "checkout", "-q", "main")
    m1 = commit(repo, {"c": "1"})
    git(repo, "merge", "-q", "--no-ff", "-m", "merge", "side")
    merge = git(repo, "rev-parse", "HEAD")
    m2 = commit(repo, {"d": "1"})
    with GitRepository(repo) as g:
        pairs = g.first_parent(root, "main")
        assert pairs == [(m1, root), (merge, m1), (m2, merge)]
        assert g.merge_base(side, m1) == root and g.merge_base(side, m2) == side
        assert g.is_ancestor(root, m2) and not g.is_ancestor(m2, root)
        assert set(g.changed(m1, merge)) == {"b"}  # first-parent diff of a merge
        date, subject = g.commit_info(merge)
        assert subject == "merge" and "T" in date


def test_unknown_and_option_like_refs(tmp_path: Path) -> None:
    repo = init(tmp_path / "r")
    commit(repo, {"a": "1"})
    with GitRepository(repo) as g:
        with pytest.raises(GitError, match="unknown revision"):
            g.resolve("nope")
        with pytest.raises(GitError, match="invalid revision"):
            g.resolve("--output=/tmp/x")
        with pytest.raises(GitError):
            g.tree("-h")
    with pytest.raises(GitError, match="not a git repository"):
        GitRepository(tmp_path / "missing")


def test_shallow_clone_reports_truncated_history(tmp_path: Path) -> None:
    origin = init(tmp_path / "origin")
    other = commit(origin, {"o": "1"})  # unrelated history, so the range walks to the boundary
    git(origin, "checkout", "-q", "-f", "--orphan", "work")
    first = commit(origin, {"a": "1"})
    commit(origin, {"a": "2"})
    tip = commit(origin, {"a": "3"})
    git(origin, "branch", "-M", "work", "main2")
    git(origin, "branch", "-f", "other", other)
    clone = tmp_path / "clone"
    git(tmp_path, "clone", "-q", "--depth", "2", "--no-single-branch", f"file://{origin}", str(clone))
    with GitRepository(clone) as g:
        assert g.shallow
        assert g.tree(tip)["a"]
        with pytest.raises(GitError, match="unknown revision"):
            g.resolve(first)
        with pytest.raises(GitError, match="shallow"):
            g.first_parent(other, tip)
        with pytest.raises(GitError, match="shallow"):
            g.merge_base(other, tip)


def test_never_touches_worktree_or_refs(tmp_path: Path) -> None:
    repo = init(tmp_path / "r")
    first = commit(repo, {"a.py": "1"})
    commit(repo, {"a.py": "2"})
    (repo / "a.py").write_text("dirty")
    before = (git(repo, "status", "--porcelain"), git(repo, "for-each-ref"), (repo / ".git/config").read_text())
    with GitRepository(repo) as g:
        g.tree(first)
        g.read_blob(g.tree(first)["a.py"])
        g.renames(first, "HEAD")
    after = (git(repo, "status", "--porcelain"), git(repo, "for-each-ref"), (repo / ".git/config").read_text())
    assert before == after and (repo / "a.py").read_text() == "dirty"


def test_prefetch_is_noop_without_partial_clone(tmp_path: Path) -> None:
    repo = init(tmp_path / "r")
    head = commit(repo, {"a": "1"})
    with GitRepository(repo) as g:
        assert not g.partial
        assert g.prefetch(g.tree(head).values()) == 0


def test_prefetch_fetches_missing_blobs_in_blobless_clone(tmp_path: Path) -> None:
    origin = init(tmp_path / "origin")
    git(origin, "config", "uploadpack.allowFilter", "true")
    git(origin, "config", "uploadpack.allowAnySHA1InWant", "true")
    head = commit(origin, {"a.py": "one\n", "b.py": "two\n"})
    clone = tmp_path / "clone"
    git(tmp_path, "clone", "-q", "--filter=blob:none", "--no-checkout", f"file://{origin}", str(clone))
    with GitRepository(clone) as g:
        assert g.partial
        shas = list(g.tree(head).values())
        assert g.prefetch(shas) == 2
        assert g.prefetch(shas) == 0
        assert g.read_blob(g.tree(head)["b.py"]) == b"two\n"
