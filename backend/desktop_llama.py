"""Run the bundled llama-server, which embeds text on this Mac.

It serves ``POST /v1/embeddings`` with the model name ``qwen`` on a loopback port
the system picks, and only to callers that send its token as a bearer token.
Files come from ``desktop/prepare-llama.sh``.
"""

import hashlib
import os
import queue
import re
import secrets
import subprocess
import tempfile
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path

import httpx


MODEL_ALIAS = "qwen"
DIMENSIONS = 1024
CONTEXT_TOKENS = 8192
"""The most tokens one input may have; a longer one is refused, not cut."""
START_SECONDS = 120
STOP_SECONDS = 5

_LISTENING = re.compile(r"listening on (http://127\.0\.0\.1:\d+)\s*$")
# Waits for the backend to exit, however it does, then stops the server. Its
# standard input is a pipe only the backend holds. The start time tells the server
# from a later process with the same ID.
_WATCHDOG = '''
started=$(/bin/ps -o lstart= -p "$1")
read -r _
[ "$(/bin/ps -o lstart= -p "$1")" = "$started" ] && kill "$1"
'''


class LlamaError(RuntimeError):
    """The server did not start."""


@dataclass(eq=False)
class LlamaServer:
    """A running server. ``stop`` may be called more than once."""

    url: str
    token: str = field(repr=False)
    digest: str
    """SHA-256 of the model file."""
    process: subprocess.Popen[str]
    _watchdog: subprocess.Popen[bytes] = field(repr=False)

    def stop(self) -> None:
        _stop(self.process, self._watchdog)


def start(resources: Path, data: Path) -> LlamaServer:
    """Start the server and return once it embeds. Blocks for up to two minutes."""

    binary = (resources / "llama" / "llama-server").resolve()
    model = (resources / "models" / "qwen.gguf").resolve()
    for path in (binary, model):
        if not path.is_file():
            raise LlamaError(f"{path} is missing")
    data = data.resolve()
    data.mkdir(mode=0o700, parents=True, exist_ok=True)

    deadline = time.monotonic() + START_SECONDS
    token = secrets.token_hex(32)
    # mkstemp makes the file private. The server reads it once, while starting.
    descriptor, key_file = tempfile.mkstemp(dir=data, prefix=".llama-key-")
    process = watchdog = None
    try:
        with os.fdopen(descriptor, "w") as file:
            file.write(token)
        process = _launch(binary, model, Path(key_file), data)
        watchdog = _watch(process)
        output = _follow(process)
        with model.open("rb") as file:
            digest = hashlib.file_digest(file, "sha256").hexdigest()
        url = _wait_for_url(process, output, deadline)
        _check_embedding(url, token, deadline)
        return LlamaServer(url, token, digest, process, watchdog)
    except BaseException:
        if process is not None:
            _stop(process, watchdog)
        raise
    finally:
        Path(key_file).unlink(missing_ok=True)


def _launch(binary: Path, model: Path, key_file: Path, data: Path) -> subprocess.Popen[str]:
    context = str(CONTEXT_TOKENS)
    return subprocess.Popen(
        [
            str(binary),
            "--model", str(model),
            "--alias", MODEL_ALIAS,
            "--host", "127.0.0.1",
            "--port", "0",
            "--api-key-file", str(key_file),
            "--cors-origins", "localhost",
            "--embeddings",
            "--pooling", "last",
            # An input must fit one physical batch to be pooled. More slots would
            # each need their own context memory and are hardly faster.
            "--ctx-size", context,
            "--batch-size", context,
            "--ubatch-size", context,
            "--parallel", "1",
            "--offline",
            "--no-ui",
            "--no-slots",
        ],
        # Nothing inherited: LLAMA_ARG_* variables would change the options.
        env={"HOME": str(data), "PATH": "/usr/bin:/bin"},
        cwd=data,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        errors="replace",
    )  # fmt: skip


def _watch(process: subprocess.Popen[str]) -> subprocess.Popen[bytes]:
    return subprocess.Popen(
        ["/bin/sh", "-c", _WATCHDOG, "sh", str(process.pid)],
        env={},
        stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        # Outlives a signal sent to the backend's process group.
        start_new_session=True,
    )


@dataclass
class _Output:
    url: queue.SimpleQueue[str | None] = field(default_factory=queue.SimpleQueue)
    """Receives the server's address, and ``None`` when its output ends."""
    last_lines: deque[str] = field(default_factory=lambda: deque(maxlen=20))


def _follow(process: subprocess.Popen[str]) -> _Output:
    """Read the server's log until it exits, so that it never blocks on a full pipe."""

    output = _Output()

    def read() -> None:
        with process.stdout as lines:
            for line in lines:
                output.last_lines.append(line)
                if match := _LISTENING.search(line):
                    output.url.put(match[1])
        output.url.put(None)

    threading.Thread(target=read, name="llama-output", daemon=True).start()
    return output


def _wait_for_url(process: subprocess.Popen[str], output: _Output, deadline: float) -> str:
    try:
        url = output.url.get(timeout=max(0, deadline - time.monotonic()))
    except queue.Empty:
        raise LlamaError("llama-server did not start in time") from None
    if url is None:
        log = "".join(output.last_lines)
        raise LlamaError(f"llama-server exited with code {process.wait()}:\n{log}")
    return url


def _check_embedding(url: str, token: str, deadline: float) -> None:
    """Embed one text, which also prepares the GPU for the first real request."""

    timeout = max(1, deadline - time.monotonic())
    try:
        with httpx.Client(trust_env=False, timeout=timeout) as client:
            response = client.post(
                f"{url}/v1/embeddings",
                headers={"Authorization": f"Bearer {token}"},
                json={"model": MODEL_ALIAS, "input": ["ready"]},
            )
        response.raise_for_status()
        dimensions = len(response.json()["data"][0]["embedding"])
    except (httpx.HTTPError, ValueError, LookupError, TypeError) as exc:
        raise LlamaError(f"llama-server could not embed: {type(exc).__name__}") from exc
    if dimensions != DIMENSIONS:
        raise LlamaError(f"The model returned {dimensions} dimensions, not {DIMENSIONS}")


def _stop(process: subprocess.Popen[str], watchdog: subprocess.Popen[bytes] | None) -> None:
    # The watchdog goes first, so that it cannot act on a reused process ID.
    if watchdog is not None:
        watchdog.kill()
        watchdog.wait()
        watchdog.stdin.close()
    process.terminate()
    try:
        process.wait(STOP_SECONDS)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait()
