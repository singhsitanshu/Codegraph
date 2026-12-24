"""Read a git repository's objects without touching its working tree, refs or config."""

from __future__ import annotations

import os
import subprocess
import threading
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

_SYMLINK_MODE = "120000"
_PREFETCH_BATCH = 2000


class GitError(RuntimeError):
    """A git operation failed in a way the caller should show as is."""


@dataclass(frozen=True, slots=True)
class TreeEntry:
    sha: str
    size: int  # -1 when unknown (partial clone)


def _decode(raw: bytes) -> str:
    # surrogateescape keeps non-UTF-8 names round-trippable.
    return raw.decode("utf-8", "surrogateescape")


class GitRepository:
    def __init__(self, path: str | os.PathLike[str]) -> None:
        self.path = str(Path(path))
        self._env = {
            **os.environ,
            "GIT_OPTIONAL_LOCKS": "0",
            "GIT_TERMINAL_PROMPT": "0",
            "LC_ALL": "C",
        }
        self._lock = threading.Lock()
        self._batch: subprocess.Popen[bytes] | None = None
        self._resolved: dict[str, str] = {}
        self._trees: dict[str, dict[str, TreeEntry]] = {}
        self._tree_order: list[str] = []
        try:
            self._git("rev-parse", "--git-dir")
        except GitError as exc:
            raise GitError(f"{self.path} is not a git repository: {exc}") from exc
        self.shallow = self._git("rev-parse", "--is-shallow-repository").strip() == b"true"
        self.partial = self._detect_partial()

    # -- plumbing ---------------------------------------------------------

    def _git(self, *args: str, stdin: bytes | None = None, env: dict[str, str] | None = None) -> bytes:
        try:
            done = subprocess.run(
                ["git", "--no-optional-locks", "-C", self.path, *args],
                input=stdin,
                capture_output=True,
                env=env or self._env,
                check=False,
            )
        except FileNotFoundError as exc:
            raise GitError("git executable not found") from exc
        if done.returncode != 0:
            message = done.stderr.decode("utf-8", "replace").strip() or f"exit {done.returncode}"
            raise GitError(f"git {args[0]} failed: {message}")
        return done.stdout

    def _detect_partial(self) -> bool:
        done = subprocess.run(
            ["git", "-C", self.path, "config", "--get-regexp", r"^remote\..*\.(promisor|partialclonefilter)$"],
            capture_output=True,
            env=self._env,
            check=False,
        )
        return done.returncode == 0 and bool(done.stdout.strip())

    @staticmethod
    def _check_ref(ref: str) -> None:
        if not ref or ref.startswith("-"):
            raise GitError(f"invalid revision {ref!r}")

    def close(self) -> None:
        with self._lock:
            batch, self._batch = self._batch, None
        if batch is not None:
            try:
                assert batch.stdin is not None
                batch.stdin.close()
            except OSError:
                pass
            batch.wait()
            if batch.stdout is not None:
                batch.stdout.close()

    def __enter__(self) -> GitRepository:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def __del__(self) -> None:
        try:
            self.close()
        except Exception:
            pass

    # -- revisions --------------------------------------------------------

    def resolve(self, ref: str) -> str:
        cached = self._resolved.get(ref)
        if cached:
            return cached
        self._check_ref(ref)
        try:
            out = self._git("rev-parse", "--verify", "--quiet", "--end-of-options", f"{ref}^{{commit}}")
        except GitError as exc:
            hint = " (shallow clone: history may be truncated)" if self.shallow else ""
            raise GitError(f"unknown revision {ref!r} in {self.path}{hint}") from exc
        sha = out.decode().strip()
        if len(sha) in (40, 64):
            self._resolved[ref] = sha
        return sha

    def merge_base(self, a: str, b: str) -> str:
        a, b = self.resolve(a), self.resolve(b)
        try:
            return self._git("merge-base", a, b).decode().strip()
        except GitError as exc:
            hint = "; the clone is shallow, fetch more history" if self.shallow else ""
            raise GitError(f"no merge base for {a[:10]} and {b[:10]}{hint}") from exc

    def is_ancestor(self, ancestor: str, descendant: str) -> bool:
        a, d = self.resolve(ancestor), self.resolve(descendant)
        done = subprocess.run(
            ["git", "-C", self.path, "merge-base", "--is-ancestor", a, d],
            capture_output=True,
            env=self._env,
            check=False,
        )
        if done.returncode > 1:
            raise GitError(done.stderr.decode("utf-8", "replace").strip())
        return done.returncode == 0

    def first_parent(self, since: str, until: str) -> list[tuple[str, str]]:
        """(commit, first parent) for commits in ``since..until``, oldest first.

        ``since`` itself is excluded. Root commits have no parent and are skipped.
        """
        s, u = self.resolve(since), self.resolve(until)
        out = self._git("rev-list", "--first-parent", "--parents", "--reverse", f"{s}..{u}")
        pairs: list[tuple[str, str]] = []
        for line in out.decode().splitlines():
            parts = line.split()
            if len(parts) >= 2:
                pairs.append((parts[0], parts[1]))
            elif self.shallow:
                raise GitError(
                    f"history is truncated at {parts[0][:10]} (shallow clone); "
                    "fetch the full history before replaying"
                )
        return pairs

    def commit_info(self, commit: str) -> tuple[str, str]:
        """(author date in ISO 8601, subject)."""
        out = self._git("show", "-s", "--format=%aI%x00%s", self.resolve(commit))
        date, _, subject = out.decode("utf-8", "replace").strip("\n").partition("\x00")
        return date, subject

    # -- trees ------------------------------------------------------------

    def tree_entries(self, ref: str) -> dict[str, TreeEntry]:
        """Regular files at ``ref``. Symlinks and submodules are skipped."""
        commit = self.resolve(ref)
        cached = self._trees.get(commit)
        if cached is not None:
            return cached
        # -l makes git fetch every blob in a partial clone just to learn its size.
        flags = ["-r", "-z", "--full-tree"] if self.partial else ["-r", "-l", "-z", "--full-tree"]
        out = self._git("ls-tree", *flags, commit)
        entries: dict[str, TreeEntry] = {}
        for record in out.split(b"\0"):
            if not record:
                continue
            meta, _, raw_path = record.partition(b"\t")
            fields = meta.decode().split()
            mode, kind, sha = fields[:3]
            if kind != "blob" or mode == _SYMLINK_MODE:
                continue
            size = int(fields[3]) if len(fields) > 3 else -1
            entries[_decode(raw_path)] = TreeEntry(sha, size)
        self._trees[commit] = entries
        self._tree_order.append(commit)
        if len(self._tree_order) > 8:
            self._trees.pop(self._tree_order.pop(0), None)
        return entries

    def tree(self, ref: str) -> dict[str, str]:
        return {path: entry.sha for path, entry in self.tree_entries(ref).items()}

    def changed(self, base: str, head: str) -> dict[str, str | None]:
        """Paths that differ, mapped to the new blob sha (None when deleted)."""
        b, h = self.resolve(base), self.resolve(head)
        out = self._git("diff-tree", "-r", "-z", "--raw", "--no-renames", b, h).split(b"\0")
        changes: dict[str, str | None] = {}
        for i in range(0, len(out) - 1, 2):
            meta = out[i].lstrip(b":").split()
            old_mode, new_mode, new_sha = meta[0].decode(), meta[1].decode(), meta[3].decode()
            path = _decode(out[i + 1])
            if _SYMLINK_MODE in (old_mode, new_mode) or "160000" in (old_mode, new_mode):
                continue
            changes[path] = None if set(new_sha) == {"0"} else new_sha
        return changes

    def renames(self, base: str, head: str) -> dict[str, str]:
        b, h = self.resolve(base), self.resolve(head)
        out = self._git(
            "-c", "diff.renameLimit=5000", "diff-tree", "-r", "-M", "-z", "--name-status", b, h
        ).split(b"\0")
        renames: dict[str, str] = {}
        i = 0
        while i < len(out) and out[i]:
            status = out[i].decode()
            if status.startswith("R") and i + 2 < len(out):
                renames[_decode(out[i + 1])] = _decode(out[i + 2])
                i += 3
            else:
                i += 2
        return renames

    # -- blobs ------------------------------------------------------------

    def _start_batch(self) -> subprocess.Popen[bytes]:
        return subprocess.Popen(
            ["git", "--no-optional-locks", "-C", self.path, "cat-file", "--batch"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            env=self._env,
        )

    def read_blob(self, sha: str) -> bytes:
        if not sha or sha.startswith("-") or not all(c in "0123456789abcdef" for c in sha):
            raise GitError(f"invalid object id {sha!r}")
        with self._lock:
            for attempt in (0, 1):
                if self._batch is None or self._batch.poll() is not None:
                    self._batch = self._start_batch()
                proc = self._batch
                assert proc.stdin is not None and proc.stdout is not None
                try:
                    proc.stdin.write(sha.encode() + b"\n")
                    proc.stdin.flush()
                    header = proc.stdout.readline()
                    if not header:
                        raise BrokenPipeError
                    break
                except (BrokenPipeError, OSError):
                    proc.kill()
                    proc.wait()
                    self._batch = None
                    if attempt:
                        raise GitError("git cat-file stopped unexpectedly") from None
            fields = header.split()
            if len(fields) != 3:
                raise GitError(f"object {sha} not found (missing from a partial or shallow clone?)")
            if fields[1] != b"blob":
                size = int(fields[2])
                proc.stdout.read(size + 1)
                raise GitError(f"object {sha} is a {fields[1].decode()}, not a blob")
            size = int(fields[2])
            data = proc.stdout.read(size + 1)
            if len(data) != size + 1:
                raise GitError(f"truncated read of object {sha}")
            return data[:size]

    def prefetch(self, shas: Iterable[str]) -> int:
        """Fetch blobs absent from a partial clone in batches. Returns how many were requested."""
        if not self.partial:
            return 0
        unique = sorted(set(shas))
        env = {**self._env, "GIT_NO_LAZY_FETCH": "1"}
        missing: list[str] = []
        for i in range(0, len(unique), 50_000):
            chunk = unique[i : i + 50_000]
            out = self._git(
                "cat-file", "--batch-check", stdin=("\n".join(chunk) + "\n").encode(), env=env
            )
            missing.extend(
                sha for sha, line in zip(chunk, out.decode().splitlines()) if line.endswith("missing")
            )
        for i in range(0, len(missing), _PREFETCH_BATCH):
            batch = missing[i : i + _PREFETCH_BATCH]
            # Fetching by object id writes no refs and no FETCH_HEAD.
            self._git(
                "fetch", "--no-tags", "--no-write-fetch-head", "--recurse-submodules=no",
                "origin", *batch,
            )
        return len(missing)
