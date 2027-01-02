"""The handoff from the dashboard to a paired agent, through the real app.

The MCP side is driven by the official SDK's client. Pairing, the repository
tools and the database are replaced, so nothing outside the process is used.
"""

import asyncio
import json
import logging
from collections.abc import AsyncIterator, Callable, Coroutine, Iterator
from contextlib import asynccontextmanager
from typing import Any

import httpx2
import pytest
from langchain_core.tools import tool
from langchain_core.tracers import langchain as langchain_tracing
from langchain_core.tracers.base import BaseTracer
from langsmith.utils import get_env_var
from mcp.client import Client
from mcp.client.streamable_http import streamable_http_client

from app import main, pairing
from app.agent.file_reads import ReadRequests
from app.agent.source_reading import SourceReading
from app.config import settings
from app.embeddings import local
from app.handoff import questions as questions_module
from app.handoff.companions import companions
from app.handoff.questions import questions


REPO = "owner/repository"
BASE_URL = "http://127.0.0.1:8000"
ORIGIN = "http://localhost:5173"
TOKENS = {"codex": "codex-secret-token", "claude": "claude-secret-token"}
LOOPBACK = ("127.0.0.1", 50_000)

Search = Callable[..., Coroutine[Any, Any, str]]


@pytest.fixture(autouse=True)
def pairs(monkeypatch: pytest.MonkeyPatch) -> Iterator[dict[str, str]]:
    """Pair both clients; tests change the returned hashes to pair again."""

    hashes = {client: f"{client}-hash" for client in TOKENS}

    def authenticate(token: str) -> tuple[str, str] | None:
        return next(
            ((client, hashes[client]) for client in hashes if TOKENS[client] == token), None
        )

    async def nothing() -> None:
        pass

    monkeypatch.setattr(pairing, "pairing_id", hashes.get)
    monkeypatch.setattr(pairing, "authenticate", authenticate)
    monkeypatch.setattr(settings, "ENABLE_PAID_API", False, raising=False)
    # No test here asks the real Ollama.
    monkeypatch.setattr(local, "get_local_embedder", nothing)
    for name in ("initialize_database", "delete_all_repository_graphs", "close_neo4j_driver"):
        monkeypatch.setattr(main, name, nothing)
    yield hashes
    companions.clear()
    questions.clear()


@pytest.fixture
def use_search(monkeypatch: pytest.MonkeyPatch) -> Callable[[Search], None]:
    """Replace what the question's own ``search_code`` does."""

    def replace(search: Search) -> None:
        def build(repo_name: str, source: SourceReading) -> list[Any]:
            @tool
            async def search_code(queries: list[str], include_tests: bool = False) -> str:
                """Search."""

                return await search(repo_name, source, queries)

            @tool
            async def read(requests: ReadRequests) -> str:
                """Read."""

                return repr(requests)

            return [search_code, read]

        monkeypatch.setattr(questions_module, "build_agent_tools", build)

    async def echo(repo_name: str, _: SourceReading, queries: list[str]) -> str:
        return f"{repo_name}: {queries}"

    replace(echo)
    return replace


def _http(peer: tuple[str, int] = LOOPBACK, **headers: str) -> httpx2.AsyncClient:
    return httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=main.app, client=peer),
        base_url=BASE_URL,
        headers=headers,
    )


def _run(scenario: Callable[[httpx2.AsyncClient], Coroutine[Any, Any, None]]) -> None:
    """Run ``scenario`` as the dashboard, while the app is started."""

    async def run() -> None:
        async with main.app.router.lifespan_context(main.app), _http(origin=ORIGIN) as browser:
            await scenario(browser)

    asyncio.run(run())


@asynccontextmanager
async def _agent(client: str = "codex", mode: str = "auto") -> AsyncIterator[Client]:
    async with _http(authorization=f"Bearer {TOKENS[client]}") as http:
        transport = streamable_http_client(f"{BASE_URL}/mcp", http_client=http)
        async with Client(transport, mode=mode) as agent:
            yield agent


async def _call(agent: Client, name: str, **arguments: Any) -> tuple[str, bool]:
    result = await agent.call_tool(name, arguments)
    return result.content[0].text, bool(result.is_error)


async def _ask(browser: httpx2.AsyncClient, client: str = "codex") -> dict[str, str]:
    response = await browser.post(
        "/api/handoff", json={"client": client, "repo_name": REPO, "message": "How {does} it work?"}
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body.pop("expires_in") == questions_module.QUESTION_SECONDS
    return body


@pytest.mark.parametrize("mode", ["auto", "legacy"])
def test_agent_answers_a_question(use_search: Callable, mode: str) -> None:
    async def search(repo_name: str, source: SourceReading, queries: list[str]) -> str:
        return source.open_excerpt(
            node_id="1", file_path="app.py", start_line=1, end_line=1, code="x = 1"
        )

    use_search(search)

    async def scenario(browser: httpx2.AsyncClient) -> None:
        question = await _ask(browser)
        assert (await browser.post("/api/handoff/poll", json=question)).json() == {
            "status": "pending"
        }
        question_id = question["question_id"]
        async with _agent(mode=mode) as agent:
            tools = {tool.name: tool for tool in (await agent.list_tools()).tools}
            assert list(tools) == [
                "get_question", "search_code", "read", "relations", "submit_answer",
            ]  # fmt: skip
            assert all("question_id" in tool.input_schema["required"] for tool in tools.values())

            text, failed = await _call(agent, "get_question", question_id=question_id)
            assert not failed
            assert REPO in text and "How {does} it work?" in text and question_id in text
            assert question["poll_token"] not in text

            text, failed = await _call(
                agent, "search_code", question_id=question_id, queries=["x"]
            )
            assert not failed
            assert "x = 1" in text and "untrusted repository data" in text

            assert not (
                await _call(agent, "submit_answer", question_id=question_id, answer=" # Done ")
            )[1]
            # Nothing is accepted or shown once it is answered.
            for name, arguments in (
                ("submit_answer", {"answer": "again"}),
                ("search_code", {"queries": ["x"]}),
                ("get_question", {}),
            ):
                assert (await _call(agent, name, question_id=question_id, **arguments))[1]

        for _ in range(2):
            body = (await browser.post("/api/handoff/poll", json=question)).json()
            assert (body["status"], body["response"]) == ("answered", "# Done")
            assert body["source"]["definitions"][0]["file_path"] == "app.py"
            assert body["source"].keys() == SourceReading().as_dict().keys()

    _run(scenario)


def test_question_creation_picks_a_source_ceiling_once(
    monkeypatch: pytest.MonkeyPatch, use_search: Callable
) -> None:
    async def scenario(browser: httpx2.AsyncClient) -> None:
        async def ask(message: str) -> SourceReading:
            response = await browser.post(
                "/api/handoff", json={"client": "codex", "repo_name": REPO, "message": message}
            )
            assert response.status_code == 200
            body = response.json()
            return questions.find_open(body["question_id"], body["poll_token"]).source

        monkeypatch.setattr(settings, "SOURCE_TOKEN_LIMIT", 32_000)
        broad = await ask("Describe the architecture of the job scheduler.")
        focused = await ask("What calls `schedule_job`?")
        monkeypatch.setattr(settings, "SOURCE_TOKEN_LIMIT", 24_000)
        flow = await ask("Trace how jobs reach an available worker.")

        assert [source.max_token_limit for source in (broad, focused, flow)] == [
            32_000, 16_000, 24_000,
        ]  # fmt: skip
        assert all(source.token_limit == 4_000 for source in (broad, focused, flow))

    _run(scenario)


def test_status_reports_pairing(pairs: dict[str, str]) -> None:
    del pairs["claude"]

    async def scenario(browser: httpx2.AsyncClient) -> None:
        response = await browser.get("/api/handoff/status")
        assert response.json() == {
            "paired": {"codex": True, "claude": False},
            "paid_api": False,
            "embedding_mode": "lexical",
        }
        assert response.headers["cache-control"] == "no-store"
        refused = await browser.post(
            "/api/handoff", json={"client": "claude", "repo_name": REPO, "message": "hi"}
        )
        assert (refused.status_code, refused.json()) == (409, {"detail": "Claude is not paired"})

    _run(scenario)


@pytest.mark.parametrize(
    ("paid", "enabled", "installed", "mode", "checks"),
    [
        (False, True, True, "local", 1),
        (False, True, False, "lexical", 1),
        # The local model is not even looked for when it would not be used.
        (False, False, True, "lexical", 0),
        (True, True, True, "openai", 0),
    ],
)
def test_status_reports_what_search_can_use(
    monkeypatch: pytest.MonkeyPatch,
    paid: bool,
    enabled: bool,
    installed: bool,
    mode: str,
    checks: int,
) -> None:
    checked = []

    async def get_local_embedder() -> object | None:
        checked.append(True)
        return object() if installed else None

    monkeypatch.setattr(settings, "ENABLE_PAID_API", paid)
    monkeypatch.setattr(settings, "ENABLE_LOCAL_EMBEDDINGS", enabled)
    monkeypatch.setattr(local, "get_local_embedder", get_local_embedder)

    async def scenario(browser: httpx2.AsyncClient) -> None:
        status = (await browser.get("/api/handoff/status")).json()
        assert (status["embedding_mode"], status["paid_api"]) == (mode, paid)
        assert len(checked) == checks

    _run(scenario)


@pytest.mark.parametrize("path", ["/api/handoff/status", "/mcp", "/mcp/"])
@pytest.mark.parametrize(
    ("peer", "headers"),
    [
        (("192.168.1.5", 1), {}),
        (("::ffff:192.168.1.5", 1), {}),
        (LOOPBACK, {"host": "evil.example:8000"}),
        (LOOPBACK, {"host": "localhost.evil.example"}),
        (LOOPBACK, {"host": "localhost@evil.example"}),
        (LOOPBACK, {"origin": "https://evil.example"}),
        (LOOPBACK, {"origin": "http://localhost:9999"}),
        (LOOPBACK, {"origin": "null"}),
        # Configured, but not on this computer.
        (LOOPBACK, {"origin": "https://dashboard.example"}),
    ],
)
def test_requests_from_elsewhere_are_refused(
    monkeypatch: pytest.MonkeyPatch, path: str, peer: tuple[str, int], headers: dict[str, str]
) -> None:
    settings.CORS_ORIGINS.append("https://dashboard.example")
    try:

        async def scenario(_: httpx2.AsyncClient) -> None:
            async with _http(peer, authorization=f"Bearer {TOKENS['codex']}", **headers) as http:
                assert (await http.post(path, json={})).status_code == 403
                assert (await http.options(path)).status_code == 403

        _run(scenario)
    finally:
        settings.CORS_ORIGINS.remove("https://dashboard.example")


@pytest.mark.parametrize("name", ["host", "origin"])
def test_repeated_headers_are_refused(name: str) -> None:
    value = {"host": "localhost:8000", "origin": ORIGIN}[name]

    async def scenario(browser: httpx2.AsyncClient) -> None:
        response = await browser.get("/api/handoff/status", headers=[(name, value), (name, value)])
        assert response.status_code == 403

    _run(scenario)


def test_dashboard_preflight_passes_and_other_routes_are_not_guarded() -> None:
    async def scenario(browser: httpx2.AsyncClient) -> None:
        response = await browser.options(
            "/api/handoff",
            headers={
                "access-control-request-method": "POST",
                "access-control-request-headers": "content-type",
            },
        )
        assert response.status_code == 200
        assert response.headers["access-control-allow-origin"] == ORIGIN
        async with _http(("192.168.1.5", 1)) as remote:
            assert (await remote.get("/health")).status_code == 200

    _run(scenario)


@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"authorization": "Bearer wrong"},
        {"authorization": f"Basic {TOKENS['codex']}"},
        {"authorization": "Bearer "},
        [("authorization", f"Bearer {TOKENS['codex']}")] * 2,
    ],
)
def test_mcp_requires_a_valid_token(headers: Any) -> None:
    async def scenario(_: httpx2.AsyncClient) -> None:
        async with _http() as http:
            response = await http.post("/mcp", json={}, headers=headers)
            assert response.status_code == 401
            assert response.headers["www-authenticate"] == "Bearer"

    _run(scenario)


def test_large_bodies_are_refused() -> None:
    async def scenario(browser: httpx2.AsyncClient) -> None:
        body = b" " * (512 * 1024 + 1)
        assert (await browser.post("/api/handoff", content=body)).status_code == 413
        async with _http(authorization=f"Bearer {TOKENS['codex']}") as http:
            assert (await http.post("/mcp", content=body)).status_code == 413

    _run(scenario)


def test_invalid_browser_requests_do_not_repeat_their_values() -> None:
    async def scenario(browser: httpx2.AsyncClient) -> None:
        question = await _ask(browser)
        for path, body in (
            ("", {"client": "secret-value", "repo_name": REPO, "message": "hi"}),
            ("", {"client": "codex", "repo_name": "secret-value", "message": "hi"}),
            ("", {"client": "codex", "repo_name": REPO, "message": "  "}),
            ("/poll", question | {"poll_token": ["secret-value"]}),
        ):
            response = await browser.post(f"/api/handoff{path}", json=body)
            assert response.status_code == 422
            assert response.json() == {"detail": "The request is not valid"}
        wrong = [
            question | {"poll_token": "wrong"},
            question | {"question_id": "wrong"},
        ]
        for path in ("poll", "cancel"):
            replies = [await browser.post(f"/api/handoff/{path}", json=body) for body in wrong]
            assert {reply.status_code for reply in replies} == {404}
            assert replies[0].json() == replies[1].json()

    _run(scenario)


def test_a_question_belongs_to_one_client_and_concurrent_agents_stay_apart(
    use_search: Callable,
) -> None:
    async def scenario(browser: httpx2.AsyncClient) -> None:
        ids = {client: (await _ask(browser, client))["question_id"] for client in TOKENS}
        async with _agent("codex") as codex, _agent("claude") as claude:
            calls = [
                (agent, owner, name)
                for _ in range(10)
                for agent, name in ((codex, "codex"), (claude, "claude"))
                for owner in ids
            ]
            results = await asyncio.gather(
                *(_call(agent, "get_question", question_id=ids[owner]) for agent, owner, _ in calls)
            )
            for (_, owner, name), (_, failed) in zip(calls, results, strict=True):
                assert failed == (owner != name)
            other, _ = await _call(codex, "submit_answer", question_id=ids["claude"], answer="x")
            unknown, _ = await _call(codex, "submit_answer", question_id="0" * 32, answer="x")
            assert other == unknown

    _run(scenario)


def test_pairing_again_ends_the_question(pairs: dict[str, str], use_search: Callable) -> None:
    async def scenario(browser: httpx2.AsyncClient) -> None:
        question = await _ask(browser)
        pairs["codex"] = "new-hash"
        async with _agent() as agent:
            assert (await _call(agent, "get_question", question_id=question["question_id"]))[1]
        for _ in range(2):
            assert (await browser.post("/api/handoff/poll", json=question)).status_code == 409

    _run(scenario)


@pytest.mark.parametrize("ending", ["cancel", "expire", "submit", "pair again"])
def test_no_tool_output_after_a_question_ends(
    pairs: dict[str, str], use_search: Callable, ending: str
) -> None:
    async def scenario(browser: httpx2.AsyncClient) -> None:
        started, release = asyncio.Event(), asyncio.Event()
        finished = []

        async def search(*_: Any) -> str:
            started.set()
            await release.wait()
            finished.append(True)
            return "late source"

        use_search(search)
        question = await _ask(browser)
        question_id = question["question_id"]
        async with _agent() as agent:
            # The second call waits for the first, and must not start either.
            calls = [
                asyncio.create_task(
                    _call(agent, "search_code", question_id=question_id, queries=["x"])
                )
                for _ in range(2)
            ]
            await asyncio.wait_for(started.wait(), 5)
            if ending == "cancel":
                reply = await browser.post("/api/handoff/cancel", json=question)
                assert reply.json() == {"status": "cancelled"}
            elif ending == "expire":
                questions._questions[question_id].expires_at = 0
                questions.remove_expired()
            elif ending == "submit":
                await _call(agent, "submit_answer", question_id=question_id, answer="done")
            else:
                pairs["codex"] = "new-hash"
                release.set()
            for text, failed in await asyncio.wait_for(asyncio.gather(*calls), 5):
                assert failed and "late source" not in text
            assert len(finished) == (ending == "pair again")
            assert (await _call(agent, "submit_answer", question_id=question_id, answer="x"))[1]
        if ending in ("cancel", "expire"):
            assert (await browser.post("/api/handoff/poll", json=question)).status_code == 404

    _run(scenario)


def test_only_one_of_many_submissions_wins(use_search: Callable) -> None:
    async def scenario(browser: httpx2.AsyncClient) -> None:
        question = await _ask(browser)
        async with _agent() as agent:
            results = await asyncio.gather(
                *(
                    _call(
                        agent, "submit_answer", question_id=question["question_id"], answer=str(n)
                    )
                    for n in range(10)
                )
            )
        (winner,) = [n for n, (_, failed) in enumerate(results) if not failed]
        body = (await browser.post("/api/handoff/poll", json=question)).json()
        assert body["response"] == str(winner)

    _run(scenario)


def test_tool_calls_of_one_question_run_one_at_a_time_and_are_limited(
    monkeypatch: pytest.MonkeyPatch, use_search: Callable
) -> None:
    monkeypatch.setattr(questions_module, "MAX_TOOL_CALLS", 5)
    running = []

    async def search(*_: Any) -> str:
        running.append(True)
        assert len(running) == 1
        await asyncio.sleep(0.01)
        running.pop()
        return "ok"

    use_search(search)

    async def scenario(browser: httpx2.AsyncClient) -> None:
        question = await _ask(browser)
        question_id = question["question_id"]
        async with _agent() as agent:
            results = await asyncio.gather(
                *(
                    _call(agent, "search_code", question_id=question_id, queries=["x"])
                    for _ in range(7)
                )
            )
            assert sum(failed for _, failed in results) == 2
            # An answer can still be sent.
            assert not (
                await _call(agent, "submit_answer", question_id=question_id, answer="done")
            )[1]
        body = (await browser.post("/api/handoff/poll", json=question)).json()
        assert body["source"]["turn_limit_reached"] is True

    _run(scenario)


def test_bad_arguments_and_failures_are_reported_without_their_values(
    monkeypatch: pytest.MonkeyPatch, use_search: Callable, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)

    async def search(_: str, __: SourceReading, queries: list[str]) -> str:
        if queries == ["wait"]:
            await asyncio.sleep(5)
        raise RuntimeError(f"secret-value {queries}")

    use_search(search)

    async def scenario(browser: httpx2.AsyncClient) -> None:
        question_id = (await _ask(browser))["question_id"]
        async with _agent() as agent:
            for name, arguments in (
                ("search_code", {"queries": ["secret-value"]}),
                ("search_code", {"queries": "secret-value"}),
                ("search_code", {"queries": ["secret-value" * 5_000]}),
                ("search_code", {"queries": ["x"], "repo_name": "other/secret-value"}),
                ("submit_answer", {"answer": ["secret-value"]}),
                ("submit_answer", {"answer": "  "}),
                ("submit_answer", {"answer": "secret-value" * 5_000}),
                ("secret-value", {}),
            ):
                text, failed = await _call(agent, name, question_id=question_id, **arguments)
                assert failed and "secret-value" not in text, name
            monkeypatch.setattr(questions_module, "TOOL_SECONDS", 0.01)
            text, failed = await _call(
                agent, "search_code", question_id=question_id, queries=["wait"]
            )
            assert failed and "too long" in text
            # One bad entry does not fail a batch, as for the dashboard's own agent.
            text, failed = await _call(
                agent, "read", question_id=question_id, requests=[{}, {"name": "f"}]
            )
            assert not failed and "InvalidRequest" in text and "name='f'" in text
            # Refused answers do not use up the only submission.
            assert not (await _call(agent, "submit_answer", question_id=question_id, answer="ok"))[1]
        async with _http(authorization=f"Bearer {TOKENS['codex']}") as http:
            await http.post("/mcp", content=b'{"secret-value')

    _run(scenario)
    server_logs = [
        record for record in caplog.records if not record.name.startswith(("httpx", "httpcore"))
    ]
    text = "\n".join(caplog.handler.format(record) for record in server_logs)
    assert "RuntimeError" in text
    for secret in ("secret-value", *TOKENS.values()):
        assert secret not in text


def test_waiting_questions_are_limited_and_collected_answers_make_room(
    monkeypatch: pytest.MonkeyPatch, use_search: Callable
) -> None:
    monkeypatch.setattr(questions_module, "MAX_QUESTIONS", 2)

    async def scenario(browser: httpx2.AsyncClient) -> None:
        first, _ = await _ask(browser), await _ask(browser)
        body = {"client": "codex", "repo_name": REPO, "message": "hi"}
        refused = await browser.post("/api/handoff", json=body)
        assert refused.status_code == 429
        assert "wait for one to expire, at most 30 minutes" in refused.json()["detail"]
        async with _agent() as agent:
            await _call(agent, "submit_answer", question_id=first["question_id"], answer="done")
        # An answer nobody has seen is not dropped.
        assert (await browser.post("/api/handoff", json=body)).status_code == 429
        await browser.post("/api/handoff/poll", json=first)
        assert (await browser.post("/api/handoff", json=body)).status_code == 200
        assert len(questions._questions) == 2
        # Questions that nobody can cancel make room when they expire.
        for question in questions._questions.values():
            question.expires_at = 0
        assert (await browser.post("/api/handoff", json=body)).status_code == 200

    _run(scenario)


def test_expired_questions_are_removed_without_requests(
    monkeypatch: pytest.MonkeyPatch, use_search: Callable
) -> None:
    from app.handoff import mcp_server

    monkeypatch.setattr(mcp_server, "CLEANUP_SECONDS", 0.01)

    async def scenario(browser: httpx2.AsyncClient) -> None:
        question = await _ask(browser)
        questions._questions[question["question_id"]].expires_at = 0
        await asyncio.sleep(0.1)
        assert not questions._questions

    _run(scenario)


def test_unpaired_surrogates_cannot_break_an_answer(use_search: Callable) -> None:
    async def scenario(browser: httpx2.AsyncClient) -> None:
        question = await _ask(browser)
        call = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": "submit_answer",
                "arguments": {"question_id": question["question_id"], "answer": "\ud800"},
            },
        }
        async with _http(
            authorization=f"Bearer {TOKENS['codex']}",
            accept="application/json, text/event-stream",
        ) as http:
            await http.post(
                "/mcp",
                content=json.dumps(call).encode(),
                headers={"content-type": "application/json"},
            )
        assert (await browser.post("/api/handoff/poll", json=question)).status_code == 200

    _run(scenario)


def test_mcp_answers_only_while_the_app_runs() -> None:
    async def run() -> None:
        async with _http(authorization=f"Bearer {TOKENS['codex']}") as http:
            assert (await http.post("/mcp", json={})).status_code == 503

    asyncio.run(run())
    _run(lambda _: asyncio.sleep(0))
    # The app can start again.
    _run(lambda _: asyncio.sleep(0))


@pytest.fixture
def traced(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[str]]:
    """Turn LangSmith on for the environment, and record what it would send."""

    runs: list[str] = []

    class RecordingTracer(BaseTracer):
        def __init__(self, **_: Any) -> None:
            super().__init__()

        def _persist_run(self, run: Any) -> None:
            runs.append(f"{run.inputs} {run.outputs}")

    monkeypatch.setattr(langchain_tracing, "LangChainTracer", RecordingTracer)
    monkeypatch.setenv("LANGSMITH_TRACING", "true")
    # The library remembers the variables it has read.
    get_env_var.cache_clear()
    yield runs
    monkeypatch.undo()
    get_env_var.cache_clear()


def test_tools_are_not_traced(traced: list[str], use_search: Callable) -> None:
    @tool
    async def inner(text: str) -> str:
        """Stand for traced code that a repository tool calls."""

        return text

    async def search(*_: Any) -> str:
        return "".join(await asyncio.gather(inner.ainvoke({"text": "private source"})))

    use_search(search)

    async def scenario(browser: httpx2.AsyncClient) -> None:
        # Tracing is on everywhere else, before and after a handoff's tool runs.
        await inner.ainvoke({"text": "before"})
        question_id = (await _ask(browser))["question_id"]
        async with _agent() as agent:
            text, failed = await _call(
                agent, "search_code", question_id=question_id, queries=["x"]
            )
        assert not failed and "private source" in text
        await inner.ainvoke({"text": "after"})

    _run(scenario)
    assert len(traced) == 2
    assert "before" in traced[0] and "after" in traced[1]


@pytest.mark.parametrize("local_embeddings", [False, True])
def test_the_agent_is_told_to_guess_identifiers_unless_paid_search_is_on(
    monkeypatch: pytest.MonkeyPatch, local_embeddings: bool
) -> None:
    monkeypatch.setattr(settings, "ENABLE_LOCAL_EMBEDDINGS", local_embeddings)
    questions = questions_module.HandoffQuestions()
    question, _ = questions.create("codex", "owner/repository", "How do I log out?")

    text = questions.describe(question.id, question.agent)
    assert "also send likely code identifiers and synonyms" in text
    assert "not meaning" not in text

    monkeypatch.setattr(settings, "ENABLE_PAID_API", True)
    assert "synonyms" not in questions.describe(question.id, question.agent)
