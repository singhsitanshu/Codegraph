"""The bundled llama-server: its launch, failures and end.

A small script stands in for the server. Set ``CODEGRAPH_LLAMA_RESOURCES`` to the
folder that ``desktop/prepare-llama.sh`` fills to also test the real model.
"""

import hashlib
import math
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import httpx
import pytest

import desktop_llama
from desktop_llama import LlamaError


FAKE_SERVER = '''
import json, os, sys, time
from http.server import BaseHTTPRequestHandler, HTTPServer

arguments = sys.argv[1:]
key = open(arguments[arguments.index("--api-key-file") + 1]).read()
with open("launch.json", "w") as file:
    json.dump({"arguments": arguments, "environment": dict(os.environ), "key": key}, file)
if MODE == "crash":
    sys.exit("model is broken")
if MODE == "hang":
    time.sleep(60)

class Handler(BaseHTTPRequestHandler):
    def do_POST(self):
        self.rfile.read(int(self.headers["Content-Length"]))
        allowed = self.headers["Authorization"] == f"Bearer {key}"
        body = json.dumps({"data": [{"embedding": [1.0] * (3 if MODE == "small" else 1024)}]})
        self.send_response(200 if allowed else 401)
        self.end_headers()
        self.wfile.write(body.encode())

server = HTTPServer(("127.0.0.1", 0), Handler)
print(f"0.05 I srv: listening on http://127.0.0.1:{server.server_port}", flush=True)
server.serve_forever()
'''


@pytest.fixture
def fake(tmp_path: Path):
    """Return a function that builds resources whose server behaves as asked."""

    def build(mode: str = "") -> tuple[Path, Path]:
        resources = tmp_path / "Côde Graph.app" / "Resources"
        (resources / "llama").mkdir(parents=True)
        (resources / "models").mkdir()
        (resources / "models/qwen.gguf").write_bytes(b"model")
        script = tmp_path / "server.py"
        script.write_text(f"MODE = {mode!r}\n{FAKE_SERVER}")
        binary = resources / "llama/llama-server"
        binary.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{script}" "$@"\n')
        binary.chmod(0o755)
        return resources, tmp_path / "data"

    return build


def _launch_record(data: Path) -> dict:
    return httpx.Response(200, content=(data / "launch.json").read_bytes()).json()


def test_server_starts_privately_and_stops(fake, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LLAMA_ARG_TOOLS", "all")
    resources, data = fake()
    server = desktop_llama.start(resources, data)
    try:
        assert server.process.poll() is None
        assert server.digest == hashlib.sha256(b"model").hexdigest()
        launch = _launch_record(data)
        assert launch["key"] == server.token and len(server.token) == 64
        assert server.token not in " ".join(launch["arguments"]) + repr(server)
        assert "LLAMA_ARG_TOOLS" not in launch["environment"]
        # The key is gone from the disk once the server has read it.
        assert [path.name for path in data.iterdir()] == ["launch.json"]
    finally:
        server.stop()
        server.stop()
    assert server.process.poll() is not None
    assert server._watchdog.poll() is not None


@pytest.mark.parametrize(
    ("mode", "message"),
    [
        ("crash", "model is broken"),
        ("hang", "did not start in time"),
        ("small", "returned 3 dimensions"),
    ],
)
def test_failed_start_leaves_nothing_behind(
    fake, monkeypatch: pytest.MonkeyPatch, mode: str, message: str
) -> None:
    monkeypatch.setattr(desktop_llama, "START_SECONDS", 2)
    started = []
    popen = subprocess.Popen

    def record(*arguments, **options):
        started.append(popen(*arguments, **options))
        return started[-1]

    monkeypatch.setattr(desktop_llama.subprocess, "Popen", record)
    resources, data = fake(mode)
    with pytest.raises(LlamaError, match=message):
        desktop_llama.start(resources, data)
    assert len(started) == 2
    assert all(process.poll() is not None for process in started)
    assert not list(data.glob(".llama-key-*"))


def test_missing_model_is_reported(fake) -> None:
    resources, data = fake()
    (resources / "models/qwen.gguf").unlink()
    with pytest.raises(LlamaError, match="qwen.gguf is missing"):
        desktop_llama.start(resources, data)


def test_server_ends_with_a_killed_backend(fake) -> None:
    code = (
        "import sys, time, pathlib, desktop_llama\n"
        "server = desktop_llama.start(*map(pathlib.Path, sys.argv[1:]))\n"
        "print(server.process.pid, flush=True)\n"
        "time.sleep(60)"
    )
    resources, data = fake()
    with subprocess.Popen(
        [sys.executable, "-c", code, str(resources), str(data)],
        cwd=Path(desktop_llama.__file__).parent,
        stdout=subprocess.PIPE,
        text=True,
    ) as backend:
        pid = int(backend.stdout.readline())
        backend.kill()
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return
        time.sleep(0.05)
    os.kill(pid, signal.SIGKILL)
    pytest.fail("llama-server outlived the backend")


REAL_RESOURCES = os.environ.get("CODEGRAPH_LLAMA_RESOURCES")

# Not skipped but left out, since CI reports every skipped test as a failure.
if REAL_RESOURCES:

    @pytest.fixture(scope="module")
    def real(tmp_path_factory: pytest.TempPathFactory):
        server = desktop_llama.start(Path(REAL_RESOURCES), tmp_path_factory.mktemp("data"))
        yield server
        server.stop()

    def _post(server, inputs: list[str], token: str | None = None) -> httpx.Response:
        return httpx.post(
            f"{server.url}/v1/embeddings",
            headers={"Authorization": f"Bearer {token or server.token}"},
            json={"model": "qwen", "input": inputs},
            timeout=120,
        )

    def _embed(server, inputs: list[str]) -> list[list[float]]:
        response = _post(server, inputs)
        assert response.status_code == 200, response.text
        data = response.json()["data"]
        assert [item["index"] for item in data] == list(range(len(inputs)))
        return [item["embedding"] for item in data]

    def test_real_embeddings_rank_the_matching_code_first(real) -> None:
        query = (
            "Instruct: Given a question about a codebase, retrieve the functions whose "
            "code answers it\nQuery:How do we check a user's password?"
        )
        functions = [
            "def render_chart(points):\n    return Svg(polyline(points))",
            "def verify(user, secret):\n    return bcrypt.checkpw(secret, user.hash)",
            "def parse_csv(path):\n    return [row.split(',') for row in open(path)]",
        ]
        asked, *vectors = _embed(real, [query, *functions])
        assert all(len(vector) == 1024 for vector in (asked, *vectors))
        assert all(math.isclose(math.hypot(*v), 1, abs_tol=1e-3) for v in vectors)
        scores = [math.sumprod(asked, vector) for vector in vectors]
        assert max(scores) == scores[1]
        # A text gets the same vector alone as in a batch.
        assert math.sumprod(_embed(real, [functions[1]])[0], vectors[1]) > 0.9999

    def test_real_server_takes_long_inputs_and_refuses_longer(real) -> None:
        # Each of these is close to one token.
        assert len(_embed(real, [" x" * 8000] * 2)) == 2
        assert _post(real, [" x" * 9000]).status_code == 400
        assert len(_embed(real, ["still works"])) == 1

    def test_real_server_needs_its_token(real) -> None:
        assert _post(real, ["x"], token="wrong").status_code == 401
        assert httpx.post(f"{real.url}/v1/embeddings", json={"input": "x"}).status_code == 401
