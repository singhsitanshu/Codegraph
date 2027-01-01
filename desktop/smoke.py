#!/usr/bin/env python3
"""Check a finished CodeGraph.app before it is released.

    python3 desktop/smoke.py /absolute/path/CodeGraph.app
    python3 desktop/smoke.py /absolute/path/CodeGraph.app --online [OWNER/REPO]

Needs an Apple Silicon Mac and Python 3.9 or newer, nothing else. It exits with 0
only if every check passed, and usually takes about a minute, because it starts
the bundled server three times. It runs the server, not the app's window.

Checked: the bundle is complete and has no .env file; the server refuses requests
without the app's secret; the dashboard loads; search uses the bundled model; a
repository graph is still there after restarts; a question opens Claude Code in a
terminal that only its asker can use, and cancelling ends both; and closing the
app's pipe or SIGTERM stops the server with everything it started.

It is safe to run on a Mac with real data, also while CodeGraph is open. All
files go to a temporary folder that is deleted afterwards, the port is a free
one, and the server runs in a macOS sandbox that cannot
  - read or write this user's home folder, apart from reading the app itself,
  - ask the keychain for anything,
  - run any program but the app's own, a few system tools and a made-up "claude"
    in the temporary folder, so never the real Claude Code or Codex, or
  - reach the internet, a development database, Ollama or an open CodeGraph.

The graph is made up. While the server is stopped, the bundled database writes it
into the temporary data without a password, so none is read. ``--online`` allows
internet access, and also ingests a small public GitHub repository.
"""

import argparse
import base64
import contextlib
import http.client
import json
import os
import pwd
import re
import secrets
import select
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path


HOST = "127.0.0.1"
SESSION_HEADER = "X-CodeGraph-Session"
START_SECONDS = 240  # The app waits as long.
PORT_SECONDS = 60  # The same.
PORT_HELD = b"port-held\n"
STOP_SECONDS = 60
ORPHAN_SECONDS = 5
INGEST_SECONDS = 900
CLIENT_SECONDS = 60  # To check the client's sign-in and open it.
TERMINAL_SECONDS = 15  # For an answer in the terminal, and for its end.
EXCHANGE_SECONDS = 5  # One exchange returns what there is, so it never waits.
ONLINE_REPOSITORY = "navdeep-G/samplemod"

RESOURCES = (
    "backend/codegraph-backend",
    "jre/bin/java",
    "llama/llama-server",
    "models/qwen.gguf",
    "neo4j/lib",
    "tiktoken",
    "web/index.html",
)

# Development databases, Ollama, the development API and an open CodeGraph.
FORBIDDEN_PORTS = (7474, 7687, 8000, 11434, 48737)

SANDBOX = """
(version 1)
(allow default)

(deny file-read* file-write* (subpath (param "REAL_HOME")))
(allow file-read-metadata {ancestors})
(allow file-read* (subpath (param "APP")))
(allow file-read* file-write* (subpath (param "SCRATCH")))
; Nothing in the sandbox may change the client that it can run, nor swap it by
; moving a folder above it. The last matching rule wins, so these come after SCRATCH.
(deny file-write* (literal (param "FAKE_CLAUDE")))
(deny file-write-unlink {client_folders})
(deny file-write* (subpath (param "APP")))

(deny mach-lookup
    (global-name "com.apple.SecurityServer") (global-name "com.apple.securityd.xpc"))

(deny process-exec*)
(allow process-exec*
    (subpath (param "APP"))
    (literal "/bin/sh") (literal "/bin/bash") (literal "/bin/sleep")
    (literal "/bin/stty") (literal "/usr/bin/pgrep")
    (literal (param "FAKE_CLAUDE")))
; A sandboxed program may not run a setuid one, which ps is.
(allow process-exec* (literal "/bin/ps") (with no-sandbox))

{internet}
(deny network-outbound {ports})
"""
NO_INTERNET = """
(deny network-outbound (remote ip) (literal "/private/var/run/mDNSResponder"))
(allow network-outbound (remote ip "localhost:*"))
"""

REPOSITORY = "codegraph-smoke/synthetic"
CODE = "def greet(name):\n    return shout(name)\n"
SEED_QUERY = """
CREATE (:Repository {
    repo_name: $repo, communities_current: true, total_repo_tokens: 20,
    tokens_updated_at: datetime()
})
CREATE (file:File {
    repo_name: $repo, name: 'hello.py', path: 'hello.py', language: 'python',
    source_text: $code
})
CREATE (greet:Function {
    repo_name: $repo, entity_id: 'codegraph-smoke-greet', name: 'greet',
    qualified_name: 'greet', file_path: 'hello.py', language: 'python',
    signature: 'def greet(name)', start_line: 1, end_line: 2, raw_code: $code,
    leiden_community: 0
})
CREATE (shout:Function {
    repo_name: $repo, entity_id: 'codegraph-smoke-shout', name: 'shout',
    qualified_name: 'shout', file_path: 'hello.py', language: 'python',
    signature: 'def shout(name)', start_line: 5, end_line: 6, raw_code: 'def shout(name): ...',
    leiden_community: 0
})
CREATE (community:Community {
    repo_name: $repo, community_id: 0, name: 'Greetings', description: 'Made up.'
})
CREATE (file)-[:DEFINES]->(greet), (file)-[:DEFINES]->(shout), (greet)-[:CALLS]->(shout)
CREATE (greet)-[:IN_COMMUNITY]->(community), (shout)-[:IN_COMMUNITY]->(community)
"""
# Stands in for Claude Code: signed in to a subscription, and in a terminal it
# repeats each line it reads. It uses only what the sandbox lets it run. The options
# in its help are those the server requires of an installed Claude Code.
FAKE_CLAUDE = r"""#!/bin/sh
case "$*" in
"auth status --json")
    echo '{"loggedIn": true, "authMethod": "claude.ai", "apiProvider": "firstParty", "subscriptionType": "pro"}'
    exit 0 ;;
"--help")
    echo "--restricted --strict-mcp-config --mcp-config --tools --allowedTools --permission-mode"
    echo "--disable-slash-commands --no-chrome"
    exit 0 ;;
"--version")
    echo "0.0.0 (CodeGraph smoke test)"
    exit 0 ;;
esac

# Opening /dev/tty needs a controlling terminal, not just any terminal device.
if ! { [ -t 0 ] && [ -t 1 ] && [ -t 2 ] && (: </dev/tty) 2>/dev/null; }; then
    echo "smoke-error: this is not a terminal"
    exit 3
fi
echo "$$" >>"$HOME/fake-claude-starts"
if [ -n "${ANTHROPIC_API_KEY-}${OPENAI_API_KEY-}" ]; then
    echo "smoke-error: an API key reached the client"
    exit 3
fi
stty sane -echo
echo "smoke-ready"
while IFS= read -r line; do
    case "$line" in
    size) echo "smoke-size:$(stty size):" ;;
    *) echo "smoke-reply:$line:" ;;
    esac
done
"""
# The options Neo4j's own neo4j.conf gives Java that it needs to run.
JAVA_OPTIONS = (
    "-Xmx512m",
    "--add-opens=java.base/java.nio=ALL-UNNAMED",
    "--add-opens=java.base/java.io=ALL-UNNAMED",
    "--add-opens=java.base/sun.nio.ch=ALL-UNNAMED",
    "--add-opens=java.base/java.util.concurrent=ALL-UNNAMED",
    "--enable-native-access=ALL-UNNAMED",
    "-Dlog4j2.disable.jmx=true",
)


class SmokeError(Exception):
    """A failed check."""


def check(passed, problem):
    if not passed:
        raise SmokeError(problem)


def report(message):
    print(f"ok    {message}", flush=True)


# --- Processes ---


def descendants(root):
    """Return {(pid, start time): executable} of all processes below ``root``."""

    listing = subprocess.run(
        ["/bin/ps", "-axo", "pid=,ppid=,lstart=,comm="],
        stdout=subprocess.PIPE, check=True, env={"LC_ALL": "C"},
    ).stdout.decode("utf-8", "replace")  # fmt: skip
    children = {}
    for line in listing.splitlines():
        pid, parent, *started, executable = line.split(None, 7)
        children.setdefault(int(parent), []).append((int(pid), " ".join(started), executable))
    found = {}
    waiting = [root]
    while waiting:
        for pid, started, executable in children.get(waiting.pop(), ()):
            found[pid, started] = executable
            waiting.append(pid)
    return found


def still_running(processes):
    """Return those of ``processes`` that exist, whoever their parent is now."""

    return {key: name for key, name in descendants(0).items() if key in processes}


def kill_all(processes):
    for pid, _ in still_running(processes):
        with contextlib.suppress(ProcessLookupError):
            os.kill(pid, signal.SIGKILL)


def free_port():
    while True:
        with socket.socket() as probe:
            probe.bind((HOST, 0))
            port = probe.getsockname()[1]
        if port not in FORBIDDEN_PORTS:
            return port


class Sandbox:
    """Runs the app's programs with the limits described at the top."""

    def __init__(self, app, scratch, online):
        self.app = app
        self.scratch = scratch
        self.home = scratch / "home"
        self.temporary = scratch / "tmp"
        for folder in (self.home, self.temporary):
            folder.mkdir()
        self.fake_claude = self.home / ".local/bin/claude"
        self.fake_claude_starts = self.home / "fake-claude-starts"
        # Looked up by path resolution on the way to the app; not their contents.
        ancestors = [f'(literal "{_quote(parent)}")' for parent in app.parents]
        client_folders = [
            f'(literal "{_quote(parent)}")'
            for parent in self.fake_claude.parents
            if scratch in (parent, *parent.parents)
        ]
        profile = SANDBOX.format(
            ancestors=" ".join(ancestors),
            client_folders=" ".join(client_folders),
            internet="" if online else NO_INTERNET,
            ports=" ".join(f'(remote ip "localhost:{port}")' for port in FORBIDDEN_PORTS),
        )
        self.profile = scratch / "smoke.sb"
        self.profile.write_text(profile)

    def install_fake_claude(self):
        self.fake_claude.parent.mkdir(parents=True)
        self.fake_claude.write_text(FAKE_CLAUDE)
        self.fake_claude.chmod(0o755)

    def fake_claude_pids(self):
        """Return the process ID of every session the fake client has started."""

        try:
            return [int(pid) for pid in self.fake_claude_starts.read_text().split()]
        except FileNotFoundError:
            return []

    def start(self, command, log, environment=(), stdin=subprocess.DEVNULL, stdout=None):
        # Not $HOME, which the caller may have changed.
        real_home = Path(pwd.getpwuid(os.getuid()).pw_dir).resolve()
        with log.open("ab") as output:
            return subprocess.Popen(
                [
                    "/usr/bin/sandbox-exec", "-f", str(self.profile),
                    "-D", f"REAL_HOME={real_home}",
                    "-D", f"APP={self.app}",
                    "-D", f"SCRATCH={self.scratch}",
                    "-D", f"FAKE_CLAUDE={self.fake_claude}",
                    *map(str, command),
                ],
                env={
                    "HOME": str(self.home),
                    "TMPDIR": str(self.temporary),
                    # The fake client's folder leads, because the server looks in
                    # Homebrew's before it, where this Mac may have the real one.
                    "PATH": f"{self.fake_claude.parent}:/usr/bin:/bin:/usr/sbin:/sbin",
                    "LANG": "en_US.UTF-8",
                    **dict(environment),
                },
                cwd=self.scratch, stdin=stdin, stdout=stdout or output, stderr=output,
                start_new_session=True,
            )  # fmt: skip


def _quote(path):
    return str(path).replace("\\", "\\\\").replace('"', '\\"')


# --- The app's server ---


class Backend:
    """The bundled server, started the way CodeGraph.swift starts it."""

    def __init__(self, sandbox, data, log):
        self.app = sandbox.app
        self.port = free_port()
        self.session = secrets.token_hex(32)
        self.processes = {}
        resources = self.app / "Contents/Resources"
        self.process = sandbox.start(
            [
                resources / "backend/codegraph-backend", "serve",
                "--resources", resources, "--data", data, "--port", self.port,
            ],
            log,
            {
                "SETTINGS_ENV_FILE": "",
                "CODEGRAPH_DESKTOP": "1",
                "CORS_ORIGINS": json.dumps([f"http://{HOST}:{self.port}"]),
                # Must be ignored: the app never uses a paid provider.
                "ENABLE_PAID_API": "true",
                "OPENAI_API_KEY": "smoke-test-not-a-key",
                "ANTHROPIC_API_KEY": "smoke-test-not-a-key",
            },
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
        )  # fmt: skip

    def wait_until_port_is_held(self):
        deadline = time.monotonic() + PORT_SECONDS
        output = b""
        with self.process.stdout as pipe:
            while output != PORT_HELD:
                left = max(0, deadline - time.monotonic())
                check(select.select([pipe], [], [], left)[0], "the server did not take its port")
                part = os.read(pipe.fileno(), 64)
                check(part, "the server stopped before it held its port")
                output += part
                check(PORT_HELD.startswith(output), "the server gave an unexpected first answer")

    def wait_until_ready(self):
        self.wait_until_port_is_held()
        with contextlib.suppress(BrokenPipeError):
            self.process.stdin.write(f"{self.session}\n".encode())
            self.process.stdin.flush()
        deadline = time.monotonic() + START_SECONDS
        while time.monotonic() < deadline:
            check(self.process.poll() is None, "the server stopped while starting")
            self.processes.update(descendants(self.process.pid))
            with contextlib.suppress(OSError, http.client.HTTPException):
                if self.request("/health")[0] == 200:
                    self.processes.update(descendants(self.process.pid))
                    return
            time.sleep(0.4)
        raise SmokeError(f"the server was not ready after {START_SECONDS} seconds")

    def request(self, path, method="GET", headers=None, body=None, timeout=60):
        """Return the status, headers and body. ``headers`` replace the secret."""

        if headers is None:
            headers = {SESSION_HEADER: self.session}
        if body is not None:
            headers = {**headers, "Content-Type": "application/json"}
            body = json.dumps(body)
        connection = http.client.HTTPConnection(HOST, self.port, timeout=timeout)
        try:
            connection.request(method, path, body, headers)
            response = connection.getresponse()
            return response.status, response.headers, response.read()
        finally:
            connection.close()

    def json(self, path, **options):
        status, _, body = self.request(path, **options)
        check(status == 200, f"{path} answered {status}")
        return json.loads(body)

    def stop(self, how):
        """Stop the server and check that nothing it started is left."""

        self.processes.update(descendants(self.process.pid))
        if how == "pipe":
            self.process.stdin.close()
        else:
            self.process.send_signal(signal.SIGTERM)
        try:
            code = self.process.wait(STOP_SECONDS)
        except subprocess.TimeoutExpired:
            raise SmokeError(f"the server ran on for {STOP_SECONDS} seconds") from None
        check(code == 0, f"the server stopped with exit code {code}")
        deadline = time.monotonic() + ORPHAN_SECONDS
        while (left := still_running(self.processes)) and time.monotonic() < deadline:
            time.sleep(0.2)
        check(not left, f"still running after the stop: {sorted(set(left.values()))}")
        with socket.socket() as probe:
            check(probe.connect_ex((HOST, self.port)) != 0, "the port is still in use")

    def discard(self):
        """Kill whatever is left, after a failure."""

        self.processes.update(descendants(self.process.pid))
        if self.process.poll() is None:
            self.process.kill()
            self.process.wait()
        kill_all(self.processes)
        with contextlib.suppress(OSError):
            self.process.stdin.close()


# --- Checks ---


def check_bundle(app):
    resources = app / "Contents/Resources"
    missing = [name for name in RESOURCES if not (resources / name).exists()]
    check(not missing, f"the bundle lacks {', '.join(missing)}")
    for name in ("backend/codegraph-backend", "jre/bin/java", "llama/llama-server"):
        check(os.access(resources / name, os.X_OK), f"{name} is not executable")
    check_no_env_files(app)
    report("the bundle is complete and has no .env file")


def check_no_env_files(folder):
    found = [
        os.path.join(parent, name)
        for parent, folders, files in os.walk(folder)
        for name in folders + files
        if name.startswith(".env")
    ]
    check(not found, f"unexpected .env files: {found}")


def check_guard(backend):
    own = {SESSION_HEADER: backend.session}
    wrong = {SESSION_HEADER: secrets.token_hex(32)}
    check(backend.json("/health") == {"status": "ok"}, "/health is not ok")
    for headers, expected, case in (
        ({}, 401, "without the secret"),
        (wrong, 401, "with a wrong secret"),
        ({**own, "Host": f"attacker.example:{backend.port}"}, 403, "for another host"),
        ({**own, "Origin": "https://attacker.example"}, 403, "from another site"),
    ):
        for path in ("/health", "/api/desktop/repositories"):
            status = backend.request(path, headers=headers)[0]
            check(status == expected, f"{path} {case} answered {status}, not {expected}")
    report("requests without the app's secret are refused")


def check_dashboard(backend):
    check(backend.request("/", headers={})[0] == 401, "the dashboard opens without the secret")
    status, headers, page = backend.request("/")
    page = page.decode("utf-8")
    check(status == 200 and '<div id="root">' in page, "the dashboard page did not load")
    assets = re.findall(r'(?:src|href)="(/[^"]+)"', page)
    for suffix, kind in ((".js", "javascript"), (".css", "css")):
        check(any(asset.endswith(suffix) for asset in assets), f"the page loads no {kind}")
    # A page cannot send the secret with these, so it gets a cookie for them.
    cookie = {"Cookie": headers.get("Set-Cookie", "").partition(";")[0]}
    for asset in assets:
        check(backend.request(asset, headers={})[0] == 401, f"{asset} opens without the secret")
        status, headers, body = backend.request(asset, headers=cookie)
        check(status == 200 and body, f"{asset} answered {status}")
        for suffix, kind in ((".js", "javascript"), (".css", "css")):
            if asset.endswith(suffix):
                check(kind in headers.get("Content-Type", ""), f"{asset} has the wrong type")
    check(backend.request("/health", headers=cookie)[0] == 401, "the cookie opens the API")
    report(f"the dashboard and its {len(assets)} files load")


def check_status(backend):
    status = backend.json("/api/handoff/status")
    check(status["embedding_mode"] == "local", f"search is {status['embedding_mode']}, not local")
    check(status["paid_api"] is False, "the paid API is on")
    check(not any(status["paired"].values()), "a client of this user appears as paired")
    for name in ("jre/bin/java", "llama/llama-server"):
        program = str(backend.app / "Contents/Resources" / name)
        check(program in backend.processes.values(), f"the bundled {name} is not running")
    report("search uses the bundled model; the paid API is off and no client is paired")


def check_claude_terminal(backend, sandbox):
    """Ask a question through the fake client's terminal, then cancel it."""

    clients = backend.json("/api/handoff/status")["desktop_clients"]
    check(clients["claude"] == "ready", f"the fake Claude Code is {clients['claude']}, not ready")
    # The real one, if this Mac has it, cannot run in the sandbox.
    check(clients["codex"] in ("missing", "unknown"), f"Codex is {clients['codex']}")

    asked = {"client": "claude", "repo_name": REPOSITORY, "message": "Who calls shout?"}
    check_refused(backend, "", asked, 401, session=False)
    answer = backend.json("/api/handoff", method="POST", body=asked)
    question = {name: answer[name] for name in ("question_id", "poll_token")}
    check_only_for_asker(backend, question)
    check(not sandbox.fake_claude_pids(), "Claude Code started before the first poll")

    check(_poll(backend, question) == "pending", "the question is not pending")
    exchange(backend, question, "", "smoke-ready", CLIENT_SECONDS, starting=True)
    pids = sandbox.fake_claude_pids()
    check(len(pids) == 1, f"Claude Code started {len(pids)} times, not once")
    running = descendants(backend.process.pid)
    client = {key: name for key, name in running.items() if key[0] == pids[0]}
    check(client, "Claude Code is not a process of the server")
    backend.processes.update(running)

    # Also sends input that must not arrive, and cancels that must not work.
    check_only_for_asker(backend, question)
    word = secrets.token_hex(8)
    output = exchange(backend, question, f"{word}\r", f"smoke-reply:{word}:")
    check("intruder" not in output, "input without the question's secrets reached the terminal")
    for cols, rows in ((97, 31), (120, 40)):
        # First only the size, so that it is set when the client reads the line.
        exchange(backend, question, "", "", cols=cols, rows=rows)
        exchange(backend, question, "size\r", f"smoke-size:{rows} {cols}:", cols=cols, rows=rows)
    check(_poll(backend, question) == "pending", "the question is not pending")
    check_not_paired(backend, sandbox)
    report("a question opens Claude Code once, in a terminal only its asker can use")

    backend.json("/api/handoff/cancel", method="POST", body=question)
    for action, body in _question_requests(question):
        check_refused(backend, action, body, 404)
    deadline = time.monotonic() + TERMINAL_SECONDS
    while still_running(client):
        check(time.monotonic() < deadline, "Claude Code runs on after the question was cancelled")
        time.sleep(0.2)
    check(sandbox.fake_claude_pids() == pids, "Claude Code started again after the cancellation")
    check_not_paired(backend, sandbox)
    report("cancelling a question ends Claude Code and its terminal and leaves no pairing")


def _poll(backend, question):
    return backend.json("/api/handoff/poll", method="POST", body=question)["status"]


def _question_requests(question):
    """Yield each request about a question; the terminal's would type "intruder"."""

    typed = base64.b64encode(b"intruder\r").decode("ascii")
    yield "/poll", question
    yield "/terminal", {**question, "cols": 80, "rows": 24, "input": typed}
    yield "/cancel", question


def check_only_for_asker(backend, question):
    for action, body in _question_requests(question):
        check_refused(backend, action, body, 401, session=False)
        for name in question:
            check_refused(backend, action, {**body, name: secrets.token_hex(16)}, 404)


def check_refused(backend, action, body, expected, session=True):
    """Check that a request is refused, with or without the app's own secret."""

    wrong = {SESSION_HEADER: secrets.token_hex(32)}
    for headers in (None,) if session else ({}, wrong):
        path = f"/api/handoff{action}"
        status = backend.request(path, method="POST", headers=headers, body=body)[0]
        check(status == expected, f"{path} answered {status}, not {expected}, to a wrong request")


def exchange(
    backend, question, text, expected, seconds=TERMINAL_SECONDS, starting=False, cols=80, rows=24
):
    """Type ``text`` once, then read the terminal until it shows ``expected``."""

    waiting = text.encode()
    output = b""
    deadline = time.monotonic() + seconds
    while True:
        body = {
            **question, "cols": cols, "rows": rows,
            "input": base64.b64encode(waiting).decode("ascii"),
        }  # fmt: skip
        try:
            status, _, answer = backend.request(
                "/api/handoff/terminal", method="POST", body=body, timeout=EXCHANGE_SECONDS
            )
        except socket.timeout:  # Not a TimeoutError before Python 3.10.
            raise SmokeError("the terminal waited for output instead of answering") from None
        # Until the client is open there may be no terminal to reach.
        if not (starting and status == 409):
            check(status == 200, f"/api/handoff/terminal answered {status}")
            output += base64.b64decode(json.loads(answer)["output"], validate=True)
            waiting = b""
        if expected.encode() in output:
            return output.decode("utf-8", "replace")
        shown = output[-200:]
        check(b"smoke-error" not in output, f"the fake Claude Code refused to run: {shown}")
        check(time.monotonic() < deadline, f"the terminal shows {shown}, not {expected!r}")
        time.sleep(0.1)


def check_not_paired(backend, sandbox):
    paired = backend.json("/api/handoff/status")["paired"]
    check(not any(paired.values()), f"a question left a pairing: {paired}")
    check_no_pairing_files(sandbox)


def check_no_pairing_files(sandbox):
    # The empty folder that clients work in may stay.
    folder = sandbox.home / ".config/codegraph"
    found = [str(path) for path in folder.rglob("*") if not path.is_dir()]
    check(not found, f"the server stored pairing files: {found}")


def read_graph(backend, repository):
    """Return a repository's nodes and edges in a fixed order."""

    graph = backend.json(f"/api/graph?repo_name={repository}")
    return {
        kind: sorted(graph[kind], key=lambda item: item["id"]) for kind in ("nodes", "edges")
    }


def check_synthetic_graph(backend):
    stored = backend.json("/api/desktop/repositories")["repositories"]
    check(REPOSITORY in stored, f"the stored repositories are {stored}")
    graph = read_graph(backend, REPOSITORY)
    nodes = {node["label"]: node for node in graph["nodes"]}
    check(set(nodes) == {"hello.py", "greet", "shout"}, f"the graph has nodes {sorted(nodes)}")
    check(len(graph["edges"]) == 3, f"the graph has {len(graph['edges'])} edges, not 3")
    check(nodes["greet"]["community_name"] == "Greetings", "the community is missing")
    source = backend.json(f"/api/node/{nodes['greet']['id']}/code?repo_name={REPOSITORY}")
    check(source["code"] == CODE, "the stored code is different")
    return graph


def ingest(backend, repository):
    status, _, body = backend.request(
        "/api/ingest-repo",
        method="POST",
        body={"url": f"https://github.com/{repository}"},
        timeout=INGEST_SECONDS,
    )
    check(status == 200, f"the ingestion answered {status}")
    last = json.loads(body.splitlines()[-1])
    check(last.get("progress") == 100, f"the ingestion failed: {last.get('error')}")
    graph = read_graph(backend, last["repo_name"])
    check(graph["nodes"], "the ingested graph is empty")
    report(f"{last['repo_name']} was ingested")
    return last["repo_name"], graph


# --- The synthetic graph ---


def store_synthetic_graph(sandbox, data, log):
    """Write the graph with the bundled database, while the server is stopped."""

    found = [path for path in data.rglob("databases/neo4j") if path.is_dir()]
    check(len(found) == 1, f"expected one database in the data folder, found {len(found)}")
    store = found[0].parent.parent
    check((store / "transactions/neo4j").is_dir(), "the database's transactions are elsewhere")

    work = sandbox.scratch / "seed"
    for name in ("conf", "logs", "run", "import", "plugins"):
        (work / name).mkdir(parents=True)
    port = free_port()
    settings = {
        "server.directories.data": store,
        **{
            f"server.directories.{name}": work / name
            for name in ("logs", "run", "import", "plugins")
        },
        # Open to this Mac without a password, but only for a few seconds and with
        # nothing in it but test data. HTTP queries need Bolt to be on as well.
        "dbms.security.auth_enabled": "false",
        "server.http.enabled": "true",
        "server.http.listen_address": f"{HOST}:{port}",
        "server.bolt.enabled": "true",
        "server.bolt.listen_address": f"{HOST}:{free_port()}",
        "server.fleet_discovery.enabled": "false",
        "server.memory.pagecache.size": "64m",
        "dbms.usage_report.enabled": "false",
    }
    (work / "conf/neo4j.conf").write_text(
        "".join(f"{name}={value}\n" for name, value in settings.items())
    )
    resources = sandbox.app / "Contents/Resources"
    process = sandbox.start(
        [
            resources / "jre/bin/java", *JAVA_OPTIONS,
            "-cp", f"{resources / 'neo4j/lib'}/*",
            "org.neo4j.server.Neo4jCommunity",
            f"--home-dir={resources / 'neo4j'}", f"--config-dir={work / 'conf'}",
        ],
        log,
    )  # fmt: skip
    try:
        deadline = time.monotonic() + START_SECONDS
        while not _run_query(port, "RETURN 1", {}):
            check(process.poll() is None, "the bundled database did not start for the test data")
            check(time.monotonic() < deadline, "the bundled database took too long to start")
            time.sleep(0.4)
        stored = _run_query(port, SEED_QUERY, {"repo": REPOSITORY, "code": CODE})
        check(stored, "the synthetic graph could not be stored")
        process.terminate()
        process.wait(STOP_SECONDS)
    finally:
        if process.poll() is None:
            process.kill()
            process.wait()
    report("a synthetic graph was stored by the bundled database")


def _run_query(port, statement, parameters):
    connection = http.client.HTTPConnection(HOST, port, timeout=60)
    try:
        connection.request(
            "POST",
            "/db/neo4j/query/v2",
            json.dumps({"statement": statement, "parameters": parameters}),
            {"Content-Type": "application/json", "Accept": "application/json"},
        )
        response = connection.getresponse()
        return response.status in (200, 202) and not json.loads(response.read()).get("errors")
    except (OSError, http.client.HTTPException, ValueError):
        return False
    finally:
        connection.close()


# --- The whole run ---


@contextlib.contextmanager
def running(sandbox, data, log, stop):
    backend = Backend(sandbox, data, log)
    try:
        started = time.monotonic()
        backend.wait_until_ready()
        report(f"the server started in {time.monotonic() - started:.0f} seconds")
        yield backend
        backend.stop(stop)
        report(f"the server stopped cleanly ({'pipe closed' if stop == 'pipe' else 'SIGTERM'})")
    finally:
        backend.discard()


def smoke(app, scratch, repository):
    check_bundle(app)
    sandbox = Sandbox(app, scratch, online=repository is not None)
    data = scratch / "data"
    log = scratch / "server.log"

    with running(sandbox, data, log, "pipe") as backend:
        check_guard(backend)
        check_dashboard(backend)
        check_status(backend)
        stored = backend.json("/api/desktop/repositories")["repositories"]
        check(stored == [], f"new data already has {stored}")

    store_synthetic_graph(sandbox, data, log)
    sandbox.install_fake_claude()

    with running(sandbox, data, log, "terminate") as backend:
        graphs = {REPOSITORY: check_synthetic_graph(backend)}
        check_claude_terminal(backend, sandbox)
        if repository is not None:
            name, graph = ingest(backend, repository)
            graphs[name] = graph

    with running(sandbox, data, log, "pipe") as backend:
        check_synthetic_graph(backend)
        stored = backend.json("/api/desktop/repositories")["repositories"]
        check(set(stored) == set(graphs), f"the stored repositories are {stored}")
        for name, graph in graphs.items():
            check(read_graph(backend, name) == graph, f"{name} changed in a restart")
        check_status(backend)
        report(f"unchanged after a restart: {', '.join(graphs)}")

    check(len(sandbox.fake_claude_pids()) == 1, "Claude Code started again after a restart")
    check_no_env_files(scratch)
    check_no_pairing_files(sandbox)
    touched = [
        name for name in (".claude", ".claude.json", ".codex") if (sandbox.home / name).exists()
    ]
    check(not touched, f"the server created client settings: {touched}")
    report("no .env file or client settings were created")


def main():
    parser = argparse.ArgumentParser(
        description="Check a finished CodeGraph.app in a sandbox, with temporary data.",
        epilog="See the top of this file for what is checked and what the sandbox forbids.",
    )
    parser.add_argument("app", type=Path, help="path of CodeGraph.app")
    parser.add_argument(
        "--online",
        nargs="?",
        const=ONLINE_REPOSITORY,
        metavar="OWNER/REPO",
        help=f"also ingest a public GitHub repository (default: {ONLINE_REPOSITORY})",
    )
    parser.add_argument(
        "--keep", action="store_true", help="keep the temporary folder with the logs"
    )
    options = parser.parse_args()
    app = options.app.resolve()
    if app.suffix != ".app" or not app.is_dir():
        parser.error("the first argument must be a .app folder")
    if options.online and not re.fullmatch(r"[\w.-]+/[\w.-]+", options.online, re.ASCII):
        parser.error("--online takes OWNER/REPO")

    # So that a terminated run cleans up as well.
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))
    # Private, and outside the home folder that the sandbox closes off.
    scratch = Path(tempfile.mkdtemp(prefix="codegraph-smoke-", dir="/private/tmp"))
    try:
        smoke(app, scratch, options.online)
    except SmokeError as error:
        print(f"FAIL  {error}", file=sys.stderr)
        log = scratch / "server.log"
        if log.exists():
            lines = log.read_text(errors="replace").splitlines()[-20:]
            print("\n".join(["      The server's last output:", *lines]), file=sys.stderr)
        return 1
    finally:
        if options.keep:
            print(f"      Kept {scratch}", file=sys.stderr)
        else:
            shutil.rmtree(scratch, ignore_errors=True)
    print("CodeGraph.app passed the smoke test.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
