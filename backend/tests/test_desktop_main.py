"""The desktop backend as a real process, with fake sidecars and a fake API."""

import json
import os
import signal
import socket
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from pathlib import Path

import httpx
import pytest


BACKEND = Path(__file__).resolve().parents[1]
SESSION = "ab" * 32
HEADERS = {"X-CodeGraph-Session": SESSION}
WAIT_SECONDS = 20

# Each sidecar is a real child process. A file named "<name>.<mode>" in the data
# folder makes it fail or hang while starting. A hanging one never cleans up, as
# if it were interrupted before it could note its process.
FAKE_SIDECAR = """
import os, subprocess, time
from types import SimpleNamespace

def start(resources, data):
    assert os.environ["CODEGRAPH_DESKTOP"] == "1"
    if (data / "{name}.fail").exists():
        raise RuntimeError("password is hunter2")
    process = subprocess.Popen(
        ["/bin/sleep", "600"],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    def stop():
        process.terminate()
        process.wait()
        with (data / "stopped").open("a") as file:
            file.write("{name}\\n")
    (data / "{name}.pid").write_text(str(process.pid))
    while (data / "{name}.hang").exists():
        time.sleep(0.05)
    return SimpleNamespace(process=process, stop=stop, {fields})
"""

DRIVER = """
import os, sys, types
sys.path[:0] = sys.argv[1:3]
fake_main = types.ModuleType("app.main")
from fastapi import FastAPI
fake_main.app = FastAPI()

@fake_main.app.get("/health")
def health():
    return {"status": "ok"}

@fake_main.app.get("/api/environment")
def environment():
    return dict(os.environ)

@fake_main.app.post("/mcp")
def mcp():
    return "mcp"

import app
sys.modules["app.main"] = fake_main
import desktop_main
sys.exit(desktop_main.main(sys.argv[3:]))
"""


class Backend:
    def __init__(self, folder: Path) -> None:
        self.fakes = folder / "fakes"
        self.resources = folder / "resources"
        self.data = folder / "data"
        self.fakes.mkdir()
        self.data.mkdir()
        (self.resources / "web" / "assets").mkdir(parents=True)
        (self.resources / "tiktoken").mkdir()
        (self.resources / "web" / "index.html").write_text("dashboard")
        (self.resources / "web" / "assets" / "app.js").write_text("script")
        for name, fields in (
            ("neo4j", 'uri="bolt://fake", user="fake-user", password="fake-password"'),
            ("llama", 'url="http://fake", token="fake-token", digest="fake-digest"'),
        ):
            source = FAKE_SIDECAR.format(name=name, fields=fields)
            (self.fakes / f"desktop_{name}.py").write_text(source)
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            self.port = probe.getsockname()[1]
        self.processes: list[subprocess.Popen[bytes]] = []

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def start(self, session: str = SESSION, **environment: str) -> subprocess.Popen[bytes]:
        process = self.launch(**environment)
        process.stdin.write(f"{session}\n".encode())
        process.stdin.flush()
        return process

    def launch(self, **environment: str) -> subprocess.Popen[bytes]:
        """Start the backend without sending it a secret."""

        process = subprocess.Popen(
            [
                sys.executable, "-c", DRIVER, str(self.fakes), str(BACKEND), "serve",
                "--resources", str(self.resources),
                "--data", str(self.data),
                "--port", str(self.port),
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env={"PATH": os.environ["PATH"], "HOME": str(self.data), **environment},
        )  # fmt: skip
        self.processes.append(process)
        return process

    def ready(self) -> None:
        def healthy() -> bool:
            try:
                response = httpx.get(f"{self.url}/health", headers=HEADERS, trust_env=False)
                return response.status_code == 200
            except httpx.TransportError:
                return False

        wait_until(healthy)

    def pid(self, name: str) -> int:
        return int((self.data / f"{name}.pid").read_text())

    def runs(self, name: str) -> bool:
        try:
            os.kill(self.pid(name), 0)
        except ProcessLookupError:
            return False
        return True

    def stopped(self) -> list[str]:
        path = self.data / "stopped"
        return path.read_text().split() if path.exists() else []


def wait_until(condition: Callable[[], bool]) -> None:
    deadline = time.monotonic() + WAIT_SECONDS
    while not condition():
        assert time.monotonic() < deadline, "timed out"
        time.sleep(0.05)


def finish(process: subprocess.Popen[bytes]) -> tuple[int, str]:
    # Unlike communicate(), waiting does not close stdin, which would stop it.
    code = process.wait(WAIT_SECONDS)
    output = (process.stdout.read() + process.stderr.read()).decode()
    assert SESSION not in output and "hunter2" not in output and "fake-password" not in output
    return code, output


@pytest.fixture
def backend(tmp_path: Path) -> Iterator[Backend]:
    backend = Backend(tmp_path)
    yield backend
    for process in backend.processes:
        process.kill()
        process.wait()
        for pipe in (process.stdin, process.stdout, process.stderr):
            pipe.close()
    for name in ("neo4j", "llama"):
        try:
            os.kill(backend.pid(name), signal.SIGKILL)
        except (OSError, ValueError):
            pass


@pytest.mark.parametrize("how", ["SIGTERM", "SIGINT", "SIGHUP", "closed pipe"])
def test_stops_everything(backend: Backend, how: str) -> None:
    process = backend.start()
    backend.ready()

    if how == "closed pipe":
        process.stdin.close()
    else:
        process.send_signal(getattr(signal, how))

    assert finish(process)[0] == 0
    assert backend.stopped() == ["llama", "neo4j"]
    assert not backend.runs("neo4j") and not backend.runs("llama")


@pytest.mark.parametrize("name", ["neo4j", "llama"])
def test_closed_pipe_interrupts_startup(backend: Backend, name: str) -> None:
    (backend.data / f"{name}.hang").touch()
    process = backend.start()
    pid_file = backend.data / f"{name}.pid"
    wait_until(lambda: pid_file.exists() and pid_file.read_text() != "")

    process.stdin.close()

    assert finish(process)[0] == 0
    assert not backend.runs("neo4j")
    assert name == "neo4j" or not backend.runs("llama")
    assert backend.stopped() == ([] if name == "neo4j" else ["neo4j"])


@pytest.mark.parametrize("delay", [0, 0.05, 0.1, 0.2, 0.3, 0.4, 0.6])
def test_stopping_at_any_time_leaves_no_process(backend: Backend, delay: float) -> None:
    process = backend.start()
    time.sleep(delay)

    process.stdin.close()

    assert finish(process)[0] == 0
    for name in ("neo4j", "llama"):
        assert not (backend.data / f"{name}.pid").exists() or not backend.runs(name)


def test_failed_sidecar_stops_the_others_and_hides_its_message(backend: Backend) -> None:
    (backend.data / "llama.fail").touch()

    code, output = finish(backend.start())

    assert code == 1
    assert "RuntimeError at desktop_llama.py" in output
    assert backend.stopped() == ["neo4j"]


def test_database_exit_stops_the_backend(backend: Backend) -> None:
    process = backend.start()
    backend.ready()

    os.kill(backend.pid("neo4j"), signal.SIGKILL)

    code, output = finish(process)
    assert code == 1
    assert "The database stopped unexpectedly." in output
    assert "llama" in backend.stopped()


def test_model_exit_keeps_the_backend_running(backend: Backend) -> None:
    process = backend.start()
    backend.ready()

    os.kill(backend.pid("llama"), signal.SIGKILL)

    line = b""
    while b"embedding model stopped" not in line:
        line = process.stderr.readline()
        assert line
    response = httpx.get(f"{backend.url}/api/environment", headers=HEADERS, trust_env=False)
    assert "NEO4J_URI" in response.json()
    assert not any(name.startswith("CODEGRAPH_LLAMA_") for name in response.json())


def test_second_instance_is_refused(backend: Backend) -> None:
    backend.start()
    backend.ready()

    code, output = finish(backend.start())

    assert code == 1
    assert "already running" in output
    backend.ready()
    assert backend.stopped() == []


def test_used_port_is_found_before_the_sidecars_start(backend: Backend) -> None:
    with socket.socket() as other:
        other.bind(("127.0.0.1", backend.port))
        other.listen()
        code, output = finish(backend.start())

    assert code == 1
    assert "already in use" in output
    assert "port-held" not in output
    assert not (backend.data / "neo4j.pid").exists()


def test_port_is_held_before_the_secret_is_sent(backend: Backend) -> None:
    process = backend.launch()

    # Reads to the end: the pipe must close although the backend runs on.
    assert process.stdout.read() == b"port-held\n"

    assert process.poll() is None
    with socket.socket() as other, pytest.raises(OSError):
        # On macOS not even this option lets another program take the port. Linux
        # allows that until the backend listens, so there the plain bind is tested.
        if sys.platform == "darwin":
            other.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        other.bind(("127.0.0.1", backend.port))
    assert not (backend.data / "neo4j.pid").exists()
    process.stdin.write(f"{SESSION}\n".encode())
    process.stdin.flush()
    backend.ready()


def test_app_that_quits_before_sending_the_secret_stops_the_backend(backend: Backend) -> None:
    process = backend.launch()
    assert process.stdout.readline() == b"port-held\n"

    process.stdin.close()

    code, output = finish(process)
    assert code == 1
    assert "valid session secret" in output
    assert not (backend.data / "neo4j.pid").exists()


@pytest.mark.parametrize("session", ["", "ab", "AB" * 32, "ab" * 33])
def test_invalid_session_is_refused(backend: Backend, session: str) -> None:
    code, output = finish(backend.start(session))

    assert code == 1
    assert "valid session secret" in output
    assert not (backend.data / "neo4j.pid").exists()


def test_environment_holds_only_the_desktop_settings(backend: Backend) -> None:
    backend.start(
        OPENAI_API_KEY="stale", github_token="stale", ENABLE_PAID_API="true",
        LANGSMITH_TRACING="true", SETTINGS_ENV_FILE="/stale", HTTP_PROXY="http://stale",
        SOURCE_TOKEN_LIMIT="24000",
    )  # fmt: skip
    backend.ready()

    response = httpx.get(f"{backend.url}/api/environment", headers=HEADERS, trust_env=False)

    environment = response.json()
    assert "stale" not in json.dumps(environment)
    assert "LANGSMITH_TRACING" not in environment
    expected = {
        "CODEGRAPH_DESKTOP": "1",
        "CODEGRAPH_PORT": str(backend.port),
        "SETTINGS_ENV_FILE": "",
        "ENABLE_PAID_API": "false",
        "SOURCE_TOKEN_LIMIT": "24000",
        "CORS_ORIGINS": json.dumps([backend.url]),
        "EMBEDDING_CACHE_PATH": str(backend.data / "cache" / "embeddings.sqlite3"),
        "TIKTOKEN_CACHE_DIR": str(backend.resources / "tiktoken"),
        "NEO4J_URI": "bolt://fake",
        "NEO4J_USER": "fake-user",
        "NEO4J_PASSWORD": "fake-password",
        "CODEGRAPH_LLAMA_URL": "http://fake",
        "CODEGRAPH_LLAMA_TOKEN": "fake-token",
        "CODEGRAPH_LLAMA_DIGEST": "fake-digest",
    }
    assert {name: environment.get(name) for name in expected} == expected


def test_requests_need_the_session(backend: Backend) -> None:
    backend.start()
    backend.ready()

    def status(path: str, **headers: str) -> int:
        named = {name.replace("_", "-"): value for name, value in headers.items()}
        return httpx.get(f"{backend.url}{path}", headers=named, trust_env=False).status_code

    for path in ("/", "/assets/app.js", "/health", "/api/environment", "/docs", "/missing"):
        assert status(path) == 401
        assert status(path, X_CodeGraph_Session="cd" * 32) == 401
        for wrong in (
            {"Host": f"evil.example:{backend.port}"},
            {"Host": "127.0.0.1:1"},
            {"Origin": "https://evil.example"},
            {"Origin": "http://127.0.0.1:1"},
            {"Origin": "null"},
        ):
            assert status(path, X_CodeGraph_Session=SESSION, **wrong) == 403
    assert status("/assets/../../data/backend.lock", X_CodeGraph_Session=SESSION) == 404


def test_page_cookie_opens_only_static_files(backend: Backend) -> None:
    backend.start()
    backend.ready()

    with httpx.Client(base_url=backend.url, trust_env=False) as window:
        page = window.get("/", headers=HEADERS)
        assert page.text == "dashboard"
        assert SESSION not in str(page.headers)
        assert "HttpOnly" in page.headers["set-cookie"]
        assert "SameSite=Strict" in page.headers["set-cookie"]

        assert window.get("/assets/app.js").text == "script"
        assert window.get("/health").status_code == 401
        assert window.get("/api/environment").status_code == 401
        assert window.post("/assets/app.js").status_code == 401


def test_only_exact_bearer_paths_skip_the_session(backend: Backend) -> None:
    backend.start()
    backend.ready()

    with httpx.Client(base_url=backend.url, trust_env=False) as client:
        # The fake API answers here; the real one checks the client's own token.
        assert client.post("/mcp").status_code == 200
        assert client.post("/api/handoff/companion/start").status_code in (404, 405)
        assert client.post("/mcp", headers={"Host": "evil.example"}).status_code == 403
        for path in ("/mcp/", "/mcp/x", "/mcpx", "/api/handoff", "/api/handoff/terminal", "/api/handoff/companion/a/b"):
            assert client.post(path).status_code == 401


def test_pairing_loads_no_settings_and_creates_no_data(tmp_path: Path) -> None:
    result = subprocess.run(
        [
            sys.executable, "-c",
            "import sys, desktop_main\n"
            "code = desktop_main.main(['pairing', 'run', 'claude'])\n"
            "loaded = {'app.config', 'desktop_runtime', 'desktop_neo4j'} & set(sys.modules)\n"
            "print(code, loaded)",
        ],
        cwd=BACKEND,
        env={"PATH": str(tmp_path), "HOME": str(tmp_path)},
        capture_output=True,
        text=True,
    )  # fmt: skip

    assert result.stdout.strip() == "1 set()"
    assert "`claude` was not found on PATH" in result.stderr
    assert list(tmp_path.iterdir()) == []
