"""Questions in the desktop app, answered by stand-in clients over real HTTP.

The clients are scripts that need ``node``, which only their own folder has. No
real client, sign-in or provider is used.
"""

import asyncio
import base64
import json
import os
import socket
import sys
import time
from collections.abc import Callable, Coroutine
from contextlib import nullcontext
from pathlib import Path
from typing import Any

import httpx2
import pytest
import uvicorn
import uvloop

from app import client_launch, desktop_clients, main
from app.handoff import desktop as desktop_module
from app.handoff import mcp_server
from app.handoff import questions as questions_module
from app.handoff import terminal as terminal_module
from app.handoff.questions import questions
from desktop_runtime import SESSION_HEADER, DesktopGuard
from tests.test_handoff import (
    REPO,
    pairs,  # noqa: F401
    use_search,  # noqa: F401
)


SESSION = "ab" * 32
QUESTION = "How {does} it work?"

CLIENT = '''#!/usr/bin/env node
import json, os, re, subprocess, sys, time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.request import Request, urlopen

name, args, home = Path(sys.argv[0]).name, sys.argv[1:], Path(os.environ["HOME"])
OPTIONS = """--ignore-user-config --ignore-rules --ephemeral --json --web-search --no-subagents
    --disable --restricted --strict-mcp-config --tools --allowedTools --permission-mode"""
if "--help" in args:
    sys.exit(print(OPTIONS))
if (home / "slow-status").exists() and "status" in args:
    (home / "checking").write_text(str(os.getpid()))
    time.sleep(600)
if args[:2] == ["login", "status"]:
    store = args[-1].split('"')[1]
    file = home / f"codex-status-{store}"
    sys.exit(print((file if file.exists() else home / "codex-status").read_text(), file=sys.stderr))
if args[:2] == ["auth", "status"]:
    sys.exit(print((home / "claude-status").read_text()))

child = subprocess.Popen(["/bin/sleep", "600"])
with open(home / "sessions.jsonl", "a") as log:
    log.write(json.dumps({"name": name, "args": args, "env": dict(os.environ),
                          "cwd": os.getcwd(), "pids": [os.getpid(), child.pid]}) + "\\n")

if name == "codex":
    prompt = sys.stdin.read()
    url = next(a.split("=", 1)[1].strip('"') for a in args if a.startswith("mcp_servers.codegraph.url="))
else:
    assert os.isatty(0) and os.isatty(1) and os.isatty(2)
    assert os.tcgetpgrp(os.open("/dev/tty", os.O_RDWR)) == os.getpgrp()
    prompt = args[-1]
    url = json.loads(args[args.index("--mcp-config") + 1])["mcpServers"]["codegraph"]["url"]
question = re.search("Question ID: (\\\\w+)", prompt)[1]

allowed = args[args.index("--allowedTools") + 1].split(",") if name == "claude" else []

def rpc(method, params=None):
    body = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}}
    token = os.environ[f"CODEGRAPH_{name.upper()}_TOKEN"]
    request = Request(url, json.dumps(body).encode(), {
        "Authorization": f"Bearer {token}", "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream", "MCP-Protocol-Version": "2025-06-18"})
    with urlopen(request) as response:
        return json.load(response)["result"]

def call(tool, **arguments):
    if name == "claude" and f"mcp__codegraph__{tool}" not in allowed:
        if input(f"Allow {tool}? ") != "yes":
            sys.exit("denied")
    return rpc("tools/call", {"name": tool, "arguments": {"question_id": question} | arguments})["content"][0]["text"]

def startup():
    config = json.loads(args[args.index("--settings") + 1])
    hook = config["hooks"]["UserPromptSubmit"][0]["hooks"][0]
    headers = hook["headers"] | {"Content-Type": "application/json"}
    for name in hook["allowedEnvVars"]:
        headers["Authorization"] = headers["Authorization"].replace("${" + name + "}", os.environ[name])
    body = {"hook_event_name": "UserPromptSubmit", "prompt": prompt}
    with urlopen(Request(hook["url"], json.dumps(body).encode(), headers)) as response:
        assert response.headers["Cache-Control"] == "no-store"
        return json.load(response).get("hookSpecificOutput", {}).get("additionalContext")

mode = (home / "mode").read_text() if (home / "mode").exists() else "answer"
if mode == "exit":
    print("last words" if name == "claude" else (home / "events").read_text(), flush=True)
    sys.exit(3)
if mode == "hang":
    time.sleep(600)
if mode == "flood":
    while True:
        print("x" * 1000, flush=True)
if name == "claude":
    reply = input("Trust this folder? ")
    print("size", *os.get_terminal_size(), flush=True)
    if reply != "yes":
        sys.exit("denied")
if name == "claude" and mode != "no-hook":
    with ThreadPoolExecutor() as pool:
        context = pool.submit(startup)
        if mode != "slow-mcp":
            assert "search_code" in {tool["name"] for tool in rpc("tools/list")["tools"]}
        context = context.result()
    if mode == "long-question":
        assert context is None
        assert call("get_question").endswith("é 😺\\n" * 2000 + "End of long question.")
    else:
        assert "How {does} it work?" in context
    if mode == "slow-mcp":
        assert "use ToolSearch" in prompt
        rpc("tools/list")
else:
    assert "How {does} it work?" in call("get_question")
call("submit_answer", answer=f"answer of {name}")
time.sleep(600)
'''

CLAUDE_STATUS = {
    "loggedIn": True, "authMethod": "claude.ai", "apiProvider": "firstParty",
    "email": "person@example.com", "subscriptionType": "max",
}  # fmt: skip

Scenario = Callable[[httpx2.AsyncClient], Coroutine[Any, Any, None]]


@pytest.fixture(autouse=True)
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, use_search: object) -> Path:  # noqa: F811
    folder = tmp_path / ".local/bin"
    folder.mkdir(parents=True)
    for name, text in {
        "codex": CLIENT, "claude": CLIENT, "node": f'#!/bin/sh\nexec "{sys.executable}" "$@"\n',
    }.items():  # fmt: skip
        (folder / name).write_text(text)
        (folder / name).chmod(0o755)
    (tmp_path / "codex-status").write_text("Logged in using ChatGPT")
    (tmp_path / "claude-status").write_text(json.dumps(CLAUDE_STATUS))
    monkeypatch.setattr(desktop_clients, "SYSTEM_FOLDERS", ())
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("PATH", "/usr/bin:/bin:/usr/sbin:/sbin")
    monkeypatch.setenv("CODEGRAPH_DESKTOP", "1")
    monkeypatch.setenv("OPENAI_API_KEY", "stale-key")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "stale-key")
    return tmp_path


@pytest.fixture(params=["asyncio", "uvloop"])
def run(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> Callable[[Scenario], None]:
    """Run a scenario as the app's window; the app uses uvloop."""

    async def serve(scenario: Scenario) -> None:
        with socket.create_server(("127.0.0.1", 0)) as listener:
            port = listener.getsockname()[1]
            monkeypatch.setenv("CODEGRAPH_PORT", str(port))
            guard = DesktopGuard(main.app, SESSION, port)
            server = uvicorn.Server(uvicorn.Config(guard, log_config=None, access_log=False))
            server.capture_signals = nullcontext
            serving = asyncio.create_task(server.serve([listener]))
            while not server.started:
                await asyncio.sleep(0.01)
            try:
                async with httpx2.AsyncClient(
                    base_url=f"http://127.0.0.1:{port}",
                    headers={SESSION_HEADER.decode(): SESSION},
                    trust_env=False,
                ) as window:
                    await scenario(window)
            finally:
                server.should_exit = True
                await serving

    def start(scenario: Scenario) -> None:
        factory = uvloop.new_event_loop if request.param == "uvloop" else None
        with asyncio.Runner(loop_factory=factory) as runner:
            runner.run(asyncio.wait_for(serve(scenario), 30))

    return start


async def ask(window: httpx2.AsyncClient, client: str, message: str = QUESTION) -> httpx2.Response:
    return await window.post(
        "/api/handoff",
        json={"client": client, "repo_name": REPO, "message": message},
    )


async def asked(
    window: httpx2.AsyncClient, client: str, poll: bool = True, message: str = QUESTION
) -> dict[str, str]:
    response = await ask(window, client, message)
    assert response.status_code == 200, response.text
    assert response.json().keys() == {"question_id", "poll_token", "expires_in"}
    question = {key: response.json()[key] for key in ("question_id", "poll_token")}
    if poll:
        assert (await post(window, "poll", question)).json() == {"status": "pending"}
    return question


async def post(window: httpx2.AsyncClient, action: str, body: dict[str, Any]) -> httpx2.Response:
    return await window.post(f"/api/handoff/{action}", json=body)


async def answer(window: httpx2.AsyncClient, question: dict[str, str]) -> httpx2.Response:
    while True:
        response = await post(window, "poll", question)
        if response.json() != {"status": "pending"}:
            return response
        await asyncio.sleep(0.02)


async def exchange(
    window: httpx2.AsyncClient, question: dict[str, str], typed: bytes = b"", **size: int
) -> bytes:
    body = {"cols": 80, "rows": 24, **size, "input": base64.b64encode(typed).decode()}
    response = await post(window, "terminal", question | body)
    assert response.status_code == 200, response.text
    assert response.json().keys() == {"output"}
    assert response.headers["cache-control"] == "no-store"
    return base64.b64decode(response.json()["output"])


async def printed(window: httpx2.AsyncClient, question: dict[str, str], text: bytes) -> bytes:
    output = b""
    while text not in output:
        output += await exchange(window, question)
        await asyncio.sleep(0.02)
    return output


def sessions(home: Path) -> list[dict[str, Any]]:
    log = home / "sessions.jsonl"
    return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []


async def started(home: Path, count: int = 1) -> list[dict[str, Any]]:
    while len(sessions(home)) < count:
        await asyncio.sleep(0.02)
    return sessions(home)


def runs(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


async def stopped(session: dict[str, Any]) -> None:
    deadline = time.monotonic() + 5
    while any(runs(pid) for pid in session["pids"]):
        assert time.monotonic() < deadline, "still running"
        await asyncio.sleep(0.02)


def open_files() -> int:
    return len(os.listdir("/dev/fd"))


def test_status_reports_both_clients(
    home: Path, run: Callable, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario(window: httpx2.AsyncClient) -> None:
        response = await window.get("/api/handoff/status")
        assert response.json()["desktop_clients"] == {"codex": "ready", "claude": "ready"}
        assert "person" not in response.text
        (home / "codex-status").write_text("Logged in using an API key - sk-***")
        monkeypatch.setattr(desktop_module, "STATUS_SECONDS", 0)
        response = await window.get("/api/handoff/status")
        assert response.json()["desktop_clients"] == {"codex": "unsupported", "claude": "ready"}

    run(scenario)
    assert sessions(home) == []


def test_codex_answers_after_the_first_poll(home: Path, run: Callable) -> None:
    async def scenario(window: httpx2.AsyncClient) -> None:
        for count in (1, 2):
            question = await asked(window, "codex", poll=False)
            await asyncio.sleep(0.2)
            assert len(sessions(home)) == count - 1
            response = await answer(window, question)
            assert response.json()["response"] == "answer of codex"
            assert "--json" in sessions(home)[-1]["args"]
            session = sessions(home)[-1]
            await stopped(session)
            token = session["env"]["CODEGRAPH_CODEX_TOKEN"]
            # Neither other users' process lists nor the page show the token.
            assert token not in json.dumps(session["args"]) + response.text
            assert question["question_id"] not in json.dumps(session["args"])
            refused = await window.post("/mcp", headers={"Authorization": f"Bearer {token}"})
            assert refused.status_code == 401
            assert "stale-key" not in session["env"].values()
            assert session["cwd"].endswith("/.config/codegraph/workspace")
        first, second = (s["env"]["CODEGRAPH_CODEX_TOKEN"] for s in sessions(home))
        assert first != second

    run(scenario)
    # Nothing is paired or registered with the client.
    assert [path.name for path in (home / ".config/codegraph").iterdir()] == ["workspace"]


def test_claude_asks_for_each_tool_that_is_not_approved(
    home: Path, run: Callable, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Show that the stand-in would ask, so that its silence elsewhere means something."""

    monkeypatch.setattr(client_launch, "_APPROVED_TOOLS", ("get_question",))

    async def scenario(window: httpx2.AsyncClient) -> None:
        question = await asked(window, "claude")
        await printed(window, question, b"Trust this folder?")
        await exchange(window, question, b"yes\r")
        await printed(window, question, b"Allow submit_answer?")
        assert (await post(window, "poll", question)).json() == {"status": "pending"}

    run(scenario)


def test_the_user_answers_claude_in_the_terminal(home: Path, run: Callable) -> None:
    async def scenario(window: httpx2.AsyncClient) -> None:
        question = await asked(window, "claude")
        await printed(window, question, b"Trust this folder?")
        # Nothing answers for the user.
        await asyncio.sleep(0.3)
        assert (await post(window, "poll", question)).json() == {"status": "pending"}
        await exchange(window, question, b"yes\r", cols=101, rows=37)
        # After that one prompt, our own tools run without another.
        response = await answer(window, question)
        assert response.json()["response"] == "answer of claude"
        [session] = sessions(home)
        await stopped(session)
        assert session["env"]["TERM"] == "xterm-256color"
        assert {"--restricted", "--strict-mcp-config"} <= set(session["args"])
        assert not {"-p", "--print", "--dangerously-skip-permissions"} & set(session["args"])
        assert session["args"][session["args"].index("--permission-mode") + 1] == "manual"
        assert session["env"]["CODEGRAPH_CLAUDE_TOKEN"] not in json.dumps(session["args"])
        assert session["env"]["CLAUDE_CODE_SKIP_PROMPT_HISTORY"] == "1"
        assert "How {does} it work?" not in json.dumps(session)
        body = question | {"cols": 80, "rows": 24, "input": ""}
        assert (await post(window, "terminal", body)).status_code == 404

    run(scenario)


@pytest.mark.parametrize("mode", ["no-hook", "slow-mcp", "long-question"])
def test_claude_startup_fallbacks(
    home: Path, run: Callable, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    (home / "mode").write_text(mode)
    monkeypatch.setattr(mcp_server, "_STARTUP_WAIT_SECONDS", 0.025)
    message = (
        "é 😺\n" * 2000 + "End of long question." if mode == "long-question" else QUESTION
    )

    async def scenario(window: httpx2.AsyncClient) -> None:
        question = await asked(window, "claude", message=message)
        await printed(window, question, b"Trust this folder?")
        await exchange(window, question, b"yes\r")
        assert (await answer(window, question)).json()["response"] == "answer of claude"
        [session] = sessions(home)
        await stopped(session)
        assert all(message not in value for value in [*session["args"], *session["env"].values()])

    run(scenario)


def test_claude_startup_requires_its_own_open_question(
    home: Path, run: Callable, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    (home / "mode").write_text("hang")

    async def scenario(window: httpx2.AsyncClient) -> None:
        codex = await asked(window, "codex")
        claude = await asked(window, "claude")
        launched = {session["name"]: session for session in await started(home, 2)}
        codex_token = launched["codex"]["env"]["CODEGRAPH_CODEX_TOKEN"]
        claude_token = launched["claude"]["env"]["CODEGRAPH_CLAUDE_TOKEN"]
        headers = {client_launch.CLAUDE_STARTUP_HEADER: "1"}

        async def startup(question: dict[str, str], token: str) -> httpx2.Response:
            return await window.post(
                "/mcp",
                headers={**headers, "Authorization": f"Bearer {token}"},
                json={
                    "hook_event_name": "UserPromptSubmit",
                    "prompt": client_launch.claude_question_prompt(question["question_id"]),
                },
            )

        assert (await startup(claude, "invalid")).status_code == 401
        assert (await startup(claude, codex_token)).status_code == 401
        assert (await startup(codex, claude_token)).json() == {}

        waiting = asyncio.Event()
        handle_startup = mcp_server._claude_startup

        async def observed_startup(*args: Any) -> None:
            waiting.set()
            await handle_startup(*args)

        monkeypatch.setattr(mcp_server, "_claude_startup", observed_startup)
        monkeypatch.setattr(mcp_server, "_STARTUP_WAIT_SECONDS", 20)
        pending = asyncio.create_task(startup(claude, claude_token))
        await asyncio.wait_for(waiting.wait(), 2)
        assert not pending.done()
        assert (await post(window, "cancel", claude)).status_code == 200
        assert (await asyncio.wait_for(pending, 2)).status_code == 401
        assert (await startup(claude, claude_token)).status_code == 401

    run(scenario)
    assert "How {does} it work?" not in caplog.text


def test_the_terminal_takes_the_size_of_the_page(run: Callable) -> None:
    async def scenario(window: httpx2.AsyncClient) -> None:
        question = await asked(window, "claude")
        await printed(window, question, b"Trust this folder?")
        await exchange(window, question, cols=101, rows=37)
        body = question | {"cols": 101, "rows": 37, "input": base64.b64encode(b"no\r").decode()}
        output = b""
        while (response := await post(window, "terminal", body)).status_code == 200:
            output += base64.b64decode(response.json()["output"])
            body["input"] = ""
        assert b"size 101 37" in output
        response = await answer(window, question)
        assert (response.status_code, response.json()["detail"]) == (
            409, f"Claude Code {CLOSED} If it keeps closing, run `claude` in Terminal to see why",
        )  # fmt: skip

    run(scenario)


@pytest.mark.parametrize("client", ["codex", "claude"])
@pytest.mark.parametrize("how", ["cancel", "expiry", "shutdown"])
def test_clients_stop_with_their_question(
    home: Path, run: Callable, client: str, how: str
) -> None:
    (home / "mode").write_text("hang")
    before = open_files()

    async def scenario(window: httpx2.AsyncClient) -> None:
        question = await asked(window, client)
        [session] = await started(home)
        token = session["env"][f"CODEGRAPH_{client.upper()}_TOKEN"]
        bearer = {"Authorization": f"Bearer {token}"}
        # Accepted, though the request itself makes no sense.
        assert (await window.post("/mcp", headers=bearer)).status_code not in (401, 403)
        assert (await ask(window, client)).status_code == 409
        if how == "shutdown":
            return
        if how == "cancel":
            assert (await post(window, "cancel", question)).status_code == 200
        else:
            questions._questions[question["question_id"]].expires_at = 0
            questions.remove_expired()
        assert (await window.post("/mcp", headers=bearer)).status_code == 401
        await stopped(session)
        # The next question is not held up.
        await asked(window, client)
        await started(home, 2)

    run(scenario)
    assert not any(runs(pid) for session in sessions(home) for pid in session["pids"])
    assert open_files() <= before


def test_a_question_that_was_never_polled_starts_nothing(home: Path, run: Callable) -> None:
    async def scenario(window: httpx2.AsyncClient) -> None:
        question = await asked(window, "claude", poll=False)
        assert await exchange(window, question) == b""
        assert questions._questions[question["question_id"]].expires_at < (
            time.monotonic() + questions_module.CONFIRM_SECONDS + 1
        )
        await post(window, "cancel", question)
        await asyncio.sleep(0.2)

    run(scenario)
    assert sessions(home) == []


SECRET = "source code or a token"
CLOSED = "closed before it submitted an answer. Ask again."


@pytest.mark.parametrize(
    ("message", "advice"),
    [
        (f"You’ve hit your usage limit. {SECRET}", "usage limit of your ChatGPT plan"),
        (f"unexpected status 401 Unauthorized: {SECRET}", "sign in again. Run `codex login`"),
        (f"Your access token could not be refreshed {SECRET}", "sign in again"),
        (f"stream disconnected before completion: {SECRET}", "could not reach OpenAI"),
        (f"something new: {SECRET}", CLOSED),
        (None, CLOSED),
    ],
)
def test_a_codex_that_gives_up_leads_to_advice_without_its_words(
    home: Path, run: Callable, caplog: pytest.LogCaptureFixture, message: str | None, advice: str
) -> None:
    (home / "mode").write_text("exit")
    events = [{"type": "item.completed", "text": "usage limit " * 20_000}, {"type": "error"}]
    if message:
        events.append({"type": "turn.failed", "error": {"message": message}})
    (home / "events").write_text(
        "\n".join(json.dumps(event, separators=(",", ":")) for event in events)
    )

    async def scenario(window: httpx2.AsyncClient) -> None:
        response = await answer(window, await asked(window, "codex"))
        assert response.status_code == 409
        assert advice in response.json()["detail"]
        assert SECRET not in response.text

    run(scenario)
    [session] = sessions(home)
    assert not any(runs(pid) for pid in session["pids"])
    assert SECRET not in caplog.text


def test_the_page_gets_what_claude_printed_last(home: Path, run: Callable) -> None:
    (home / "mode").write_text("exit")

    async def scenario(window: httpx2.AsyncClient) -> None:
        question = await asked(window, "claude")
        [session] = await started(home)
        await asyncio.sleep(0.3)
        assert b"last words" in await exchange(window, question)
        response = await answer(window, question)
        assert response.status_code == 409
        assert response.json()["detail"].startswith(f"Claude Code {CLOSED}")
        assert "last words" not in response.text
        await stopped(session)

        # A page that no longer looks holds nothing up.
        response = await answer(window, await asked(window, "claude"))
        assert response.status_code == 409

    run(scenario)
    assert len(sessions(home)) == 2


def test_an_ended_sign_in_is_named_when_the_client_exits(home: Path, run: Callable) -> None:
    (home / "mode").write_text("exit")

    async def scenario(window: httpx2.AsyncClient) -> None:
        question = await asked(window, "claude")
        (home / "claude-status").write_text(json.dumps(CLAUDE_STATUS | {"loggedIn": False}))
        response = await answer(window, question)
        assert "Claude Code is not signed in" in response.json()["detail"]
        report = (await window.get("/api/handoff/status")).json()
        assert report["desktop_clients"]["claude"] == "signed_out"

    run(scenario)


def test_an_unread_terminal_pauses_its_client_and_can_still_be_stopped(
    home: Path, run: Callable
) -> None:
    (home / "mode").write_text("flood")

    async def scenario(window: httpx2.AsyncClient) -> None:
        question = await asked(window, "claude")
        [session] = await started(home)
        await asyncio.sleep(0.5)
        [terminal] = desktop_module.launcher._terminals.values()
        assert len(terminal._output) == terminal_module.MAX_OUTPUT_BYTES
        output = [await exchange(window, question) for _ in range(5)]
        assert len(output[0]) == terminal_module.MAX_OUTPUT_BYTES
        # Nothing is lost: only the program's own lines follow each other.
        lines = b"".join(output).split(b"\r\n")
        assert set(lines[1:-1]) == {b"x" * 1000}
        await asyncio.sleep(0.5)
        await post(window, "cancel", question)
        await stopped(session)

    run(scenario)


def test_the_terminal_belongs_to_the_page_that_asked(home: Path, run: Callable) -> None:
    (home / "mode").write_text("hang")

    async def scenario(window: httpx2.AsyncClient) -> None:
        question = await asked(window, "claude")
        other = await asked(window, "codex")
        good = question | {"cols": 80, "rows": 24, "input": ""}
        assert (await post(window, "terminal", good)).status_code == 200
        for changes, status in (
            ({"poll_token": other["poll_token"]}, 404),
            ({"question_id": "unknown"}, 404),
            (other, 409),
            ({"cols": 0}, 422), ({"cols": 501}, 422), ({"rows": 201}, 422),
            ({"input": "not base64!"}, 422), ({"input": "é"}, 422),
            ({"input": "A" * 88_000}, 422),
        ):  # fmt: skip
            response = await post(window, "terminal", good | changes)
            assert response.status_code == status, changes
            assert question["poll_token"] not in response.text
        for headers in ({}, {SESSION_HEADER.decode(): "cd" * 32}):
            async with httpx2.AsyncClient(base_url=window.base_url, trust_env=False) as stranger:
                url = "/api/handoff/terminal"
                assert (await stranger.post(url, json=good, headers=headers)).status_code == 401

    run(scenario)


def test_a_token_reaches_only_its_own_question(home: Path, run: Callable) -> None:
    (home / "mode").write_text("hang")

    async def scenario(window: httpx2.AsyncClient) -> None:
        await asked(window, "codex")
        claude = await asked(window, "claude")
        token = {s["name"]: s for s in await started(home, 2)}["codex"]["env"][
            "CODEGRAPH_CODEX_TOKEN"
        ]
        call = {"name": "get_question", "arguments": {"question_id": claude["question_id"]}}
        async with httpx2.AsyncClient(
            base_url=window.base_url,
            trust_env=False,
            headers={
                "Authorization": f"Bearer {token}", "MCP-Protocol-Version": "2025-06-18",
                "Accept": "application/json, text/event-stream",
            },
        ) as agent:  # fmt: skip
            body = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": call}
            result = (await agent.post("/mcp", json=body)).json()["result"]
            assert result["isError"] and "does not exist" in result["content"][0]["text"]
            start = await agent.post("/api/handoff/companion/start", json={"code": "c" * 32})
            assert start.status_code == 401

    run(scenario)


@pytest.mark.parametrize(
    ("status", "detail"),
    [
        ("Not logged in", "not signed in"),
        ("Logged in using an API key - sk-***", "API key"),
        ("something new", "could not be checked"),
    ],
)
def test_a_client_that_is_not_ready_is_refused(
    home: Path, run: Callable, status: str, detail: str
) -> None:
    async def scenario(window: httpx2.AsyncClient) -> None:
        # The question does not rely on what was reported before.
        await window.get("/api/handoff/status")
        (home / "codex-status").write_text(status)
        response = await ask(window, "codex")
        assert response.status_code == 409
        assert detail in response.json()["detail"] and "sk-" not in response.text

    run(scenario)
    assert sessions(home) == []


def _use_api_key(home: Path) -> None:
    (home / "codex-status").write_text("Logged in using an API key - sk-***")
    (home / "claude-status").write_text(json.dumps(CLAUDE_STATUS | {"authMethod": "api_key"}))


def _sign_out(home: Path) -> None:
    (home / "codex-status").write_text("Not logged in")
    (home / "claude-status").write_text(json.dumps(CLAUDE_STATUS | {"loggedIn": False}))


def _replace_client(home: Path) -> None:
    for name in ("codex", "claude"):
        path = home / ".local/bin" / name
        new = path.with_suffix(".new")
        new.write_text(path.read_text())
        new.chmod(0o755)
        new.replace(path)


def _uninstall(home: Path) -> None:
    for name in ("codex", "claude"):
        (home / ".local/bin" / name).unlink()


@pytest.mark.parametrize("client", ["codex", "claude"])
@pytest.mark.parametrize(
    ("change", "detail"),
    [
        (_use_api_key, "API key"),
        (_sign_out, "is not signed in"),
        (_replace_client, "or its sign-in changed. Ask again"),
        (_uninstall, "was not found"),
    ],
)
def test_a_change_before_the_first_poll_starts_nothing(
    home: Path, run: Callable, client: str, change: Callable[[Path], None], detail: str
) -> None:
    async def scenario(window: httpx2.AsyncClient) -> None:
        question = await asked(window, client, poll=False)
        change(home)
        response = await answer(window, question)
        assert response.status_code == 409
        assert detail in response.json()["detail"] and "sk-" not in response.text

    run(scenario)
    assert sessions(home) == []


def test_a_moved_codex_sign_in_starts_nothing(home: Path, run: Callable) -> None:
    async def scenario(window: httpx2.AsyncClient) -> None:
        question = await asked(window, "codex", poll=False)
        (home / "codex-status-file").write_text("Not logged in")
        response = await answer(window, question)
        assert "or its sign-in changed" in response.json()["detail"]
        # Asking again uses the store that now has it.
        assert (await answer(window, await asked(window, "codex"))).status_code == 200

    run(scenario)
    [session] = sessions(home)
    assert 'cli_auth_credentials_store="keyring"' in session["args"]


@pytest.mark.parametrize("client", ["codex", "claude"])
def test_cancelling_during_the_last_check_starts_nothing(
    home: Path, run: Callable, client: str
) -> None:
    async def scenario(window: httpx2.AsyncClient) -> None:
        question = await asked(window, client, poll=False)
        (home / "slow-status").touch()
        await post(window, "poll", question)
        checking = home / "checking"
        while not (checking.exists() and checking.read_text()):
            await asyncio.sleep(0.02)
        assert (await post(window, "cancel", question)).status_code == 200
        # The check itself is stopped at once, not after its time limit.
        await stopped({"pids": [int(checking.read_text())]})
        (home / "slow-status").unlink()
        await asyncio.sleep(0.3)

    run(scenario)
    assert sessions(home) == []


def test_outside_the_desktop_app_nothing_changes(
    run: Callable, home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario(window: httpx2.AsyncClient) -> None:
        monkeypatch.delenv("CODEGRAPH_DESKTOP")
        assert "desktop_clients" not in (await window.get("/api/handoff/status")).json()
        question = await asked(window, "codex")
        body = question | {"cols": 80, "rows": 24, "input": ""}
        assert (await post(window, "terminal", body)).status_code == 404

    # The lifespan needs the desktop's own setting only at the start.
    run(scenario)
    assert sessions(home) == []
