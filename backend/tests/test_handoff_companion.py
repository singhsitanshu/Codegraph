"""Questions launched through a companion, from its setup code to the answer."""

import asyncio
import logging
import secrets
import time
from collections.abc import Callable
from typing import Any

import httpx2
import pytest

from app.handoff import companions as companions_module
from app.handoff import mcp_server
from app.handoff import questions as questions_module
from app.handoff.companions import companions
from app.handoff.questions import questions
from tests.test_handoff import (
    REPO,
    TOKENS,
    _agent,
    _call,
    _http,
    _run,
    pairs,  # noqa: F401
    use_search,  # noqa: F401
)


class Companion:
    """The requests that ``python -m app.pairing connect`` makes."""

    def __init__(self, client: str = "codex") -> None:
        self.client = client
        self.code = secrets.token_urlsafe(16)
        self.token = ""

    async def post(self, action: str, bearer: str | None = None, **body: Any) -> httpx2.Response:
        async with _http(authorization=f"Bearer {bearer or TOKENS[self.client]}") as http:
            return await http.post(f"/api/handoff/companion/{action}", json=body)

    async def start(self) -> None:
        response = await self.post("start", code=self.code)
        assert response.status_code == 200, response.text
        self.token = response.json()["companion_token"]

    async def tick(self, exited_id: str | None = None) -> str | None:
        exited = {} if exited_id is None else {"exited_id": exited_id}
        response = await self.post("tick", companion_token=self.token, **exited)
        assert response.status_code == 200, response.text
        assert response.json().keys() == {"question_id"}
        return response.json()["question_id"]


async def _connect(browser: httpx2.AsyncClient, client: str, code: str) -> httpx2.Response:
    return await browser.post("/api/handoff/connect", json={"client": client, "code": code})


async def _started(browser: httpx2.AsyncClient, client: str = "codex") -> tuple[Companion, str]:
    """Start a companion and connect the dashboard to it."""

    companion = Companion(client)
    await companion.start()
    response = await _connect(browser, client, companion.code)
    assert response.status_code == 200, response.text
    return companion, response.json()["launch_token"]


async def _launch(
    browser: httpx2.AsyncClient, launch_token: str, client: str = "codex"
) -> httpx2.Response:
    return await browser.post(
        "/api/handoff",
        json={
            "client": client, "repo_name": REPO, "message": "How?", "launch_token": launch_token,
        },
    )  # fmt: skip


async def _launched(browser: httpx2.AsyncClient, launch_token: str) -> dict[str, str]:
    """Launch a question and poll once, as the dashboard does."""

    response = await _launch(browser, launch_token)
    assert response.status_code == 200, response.text
    question = {key: response.json()[key] for key in ("question_id", "poll_token")}
    assert (await _poll(browser, question)).json() == {"status": "pending"}
    return question


async def _poll(browser: httpx2.AsyncClient, question: dict[str, str]) -> httpx2.Response:
    return await browser.post("/api/handoff/poll", json=question)


def test_two_questions_in_a_row_through_one_companion(use_search: Callable) -> None:  # noqa: F811
    async def scenario(browser: httpx2.AsyncClient) -> None:
        companion, launch_token = await _started(browser)
        assert await companion.tick() is None
        for answer in ("first", "second"):
            question = await _launched(browser, launch_token)
            question_id = question["question_id"]
            assert [await companion.tick() for _ in range(2)] == [question_id] * 2
            assert (await _launch(browser, launch_token)).status_code == 409
            assert (await _poll(browser, question)).json() == {"status": "pending"}
            async with _agent() as agent:
                assert not (await _call(agent, "get_question", question_id=question_id))[1]
                await _call(agent, "submit_answer", question_id=question_id, answer=answer)
            assert await companion.tick() is None
            # The client exits after answering, which changes nothing.
            assert await companion.tick(exited_id=question_id) is None
            assert (await _poll(browser, question)).json()["response"] == answer

    _run(scenario)


def test_two_failed_questions_in_a_row_are_not_launched_again(
    use_search: Callable,  # noqa: F811
) -> None:
    async def scenario(browser: httpx2.AsyncClient) -> None:
        companion, launch_token = await _started(browser)
        for _ in range(2):
            question = await _launched(browser, launch_token)
            question_id = question["question_id"]
            assert await companion.tick(exited_id="another") == question_id
            for _ in range(2):  # A repeated report is harmless.
                assert await companion.tick(exited_id=question_id) is None
            for _ in range(2):
                response = await _poll(browser, question)
                assert response.status_code == 409
                assert "closed before" in response.json()["detail"]
            async with _agent() as agent:
                assert (
                    await _call(agent, "submit_answer", question_id=question_id, answer="late")
                )[1]
            assert await companion.tick() is None

    _run(scenario)


def test_a_question_starts_only_after_its_page_polls(
    use_search: Callable,  # noqa: F811
) -> None:
    async def scenario(browser: httpx2.AsyncClient) -> None:
        companion, launch_token = await _started(browser)
        question = (await _launch(browser, launch_token)).json()
        assert question.pop("expires_in") == questions_module.QUESTION_SECONDS
        stored = questions._questions[question["question_id"]]
        assert stored.expires_at - time.monotonic() <= questions_module.CONFIRM_SECONDS
        assert await companion.tick() is None
        # Only the page that asked can start it.
        assert (await _poll(browser, question | {"poll_token": "wrong"})).status_code == 404
        assert await companion.tick() is None

        assert (await _poll(browser, question)).json() == {"status": "pending"}
        assert await companion.tick() == question["question_id"]
        assert stored.expires_at - time.monotonic() > questions_module.CONFIRM_SECONDS
        # Later polls do not extend it.
        expires_at = stored.expires_at
        await _poll(browser, question)
        assert stored.expires_at == expires_at

    _run(scenario)


def test_a_page_that_vanished_starts_nothing_and_frees_the_companion(
    monkeypatch: pytest.MonkeyPatch, use_search: Callable  # noqa: F811
) -> None:
    monkeypatch.setattr(questions_module, "CONFIRM_SECONDS", 0.2)

    async def scenario(browser: httpx2.AsyncClient) -> None:
        companion, launch_token = await _started(browser)
        lost = (await _launch(browser, launch_token)).json()
        del lost["expires_in"]
        assert await companion.tick() is None
        assert (await _launch(browser, launch_token)).status_code == 409
        await asyncio.sleep(0.3)
        assert await companion.tick() is None
        assert not questions._questions
        assert (await _poll(browser, lost)).status_code == 404

        question = await _launched(browser, launch_token)
        assert await companion.tick() == question["question_id"]

    _run(scenario)


@pytest.mark.parametrize("ending", ["cancel", "expire"])
def test_an_ended_question_stops_its_client_and_frees_the_companion(
    use_search: Callable, ending: str  # noqa: F811
) -> None:
    async def scenario(browser: httpx2.AsyncClient) -> None:
        companion, launch_token = await _started(browser)
        first = await _launched(browser, launch_token)
        assert await companion.tick() == first["question_id"]
        if ending == "cancel":
            await browser.post("/api/handoff/cancel", json=first)
        else:
            questions._questions[first["question_id"]].expires_at = 0
        # The next question may be asked before the companion noticed.
        second = await _launched(browser, launch_token)
        assert await companion.tick(exited_id=first["question_id"]) == second["question_id"]

    _run(scenario)


@pytest.mark.parametrize("ending", ["stop", "silence", "revoke", "pair again"])
def test_losing_the_companion_fails_the_question(
    pairs: dict[str, str], use_search: Callable, ending: str  # noqa: F811
) -> None:
    async def scenario(browser: httpx2.AsyncClient) -> None:
        companion, launch_token = await _started(browser)
        question = await _launched(browser, launch_token)
        if ending == "stop":
            response = await companion.post("stop", companion_token=companion.token)
            assert response.json() == {"status": "stopped"}
        elif ending == "silence":
            companions._companions["codex"].seen_at -= companions_module.HEARTBEAT_SECONDS + 1
        elif ending == "revoke":
            del pairs["codex"]
        else:
            pairs["codex"] = "new-hash"

        response = await _poll(browser, question)
        assert response.status_code == 409
        # The launch token died too, and is never treated as a manual handoff.
        assert (await _launch(browser, launch_token)).status_code == 409
        assert len(questions._questions) == 1
        late = await companion.post("tick", companion_token=companion.token)
        assert late.status_code == (401 if ending == "revoke" else 404)
        if ending != "revoke":
            replacement, _ = await _started(browser)
            assert await replacement.tick() is None

    _run(scenario)


def test_a_silent_companion_is_noticed_without_requests(
    monkeypatch: pytest.MonkeyPatch, use_search: Callable  # noqa: F811
) -> None:
    monkeypatch.setattr(mcp_server, "CLEANUP_SECONDS", 0.01)
    monkeypatch.setattr(companions_module, "HEARTBEAT_SECONDS", 0.2)

    async def scenario(browser: httpx2.AsyncClient) -> None:
        _, launch_token = await _started(browser)
        question_id = (await _launched(browser, launch_token))["question_id"]
        await asyncio.sleep(0.4)
        assert not companions._companions
        assert not questions._questions[question_id].is_open

    _run(scenario)


def test_setup_code_works_once_and_expires() -> None:
    async def scenario(browser: httpx2.AsyncClient) -> None:
        companion = Companion()
        await companion.start()
        # Only one of several attempts at once gets the launch token.
        attempts = await asyncio.gather(
            *(_connect(browser, "codex", companion.code) for _ in range(5))
        )
        assert sorted(attempt.status_code for attempt in attempts) == [200, 404, 404, 404, 404]

        other = Companion("claude")
        await other.start()
        assert (await _connect(browser, "codex", other.code)).status_code == 404
        companions._companions["claude"].started_at -= companions_module.CODE_SECONDS + 1
        assert (await _connect(browser, "claude", other.code)).status_code == 404

    _run(scenario)


def test_wrong_setup_codes_are_limited() -> None:
    async def scenario(browser: httpx2.AsyncClient) -> None:
        companion = Companion()
        await companion.start()
        for _ in range(companions_module.MAX_WRONG_CODES):
            assert (await _connect(browser, "codex", "wrong")).status_code == 404
        assert (await _connect(browser, "codex", companion.code)).status_code == 429
        companions._wrong_codes[0] -= companions_module.WRONG_CODE_SECONDS + 1
        assert (await _connect(browser, "codex", companion.code)).status_code == 200

    _run(scenario)


def test_launch_tokens_belong_to_one_client(use_search: Callable) -> None:  # noqa: F811
    async def scenario(browser: httpx2.AsyncClient) -> None:
        codex, codex_launch = await _started(browser, "codex")
        claude, claude_launch = await _started(browser, "claude")
        for token in (codex_launch, claude.token, "wrong", ""):
            assert (await _launch(browser, token, "claude")).status_code == 409
        assert not questions._questions

        # Both clients can work at the same time, each on its own question.
        ids = {}
        for client, token in (("codex", codex_launch), ("claude", claude_launch)):
            question = (await _launch(browser, token, client)).json()
            ids[client] = question["question_id"]
            del question["expires_in"]
            assert (await _poll(browser, question)).status_code == 200
        assert (await codex.tick(), await claude.tick()) == (ids["codex"], ids["claude"])

        # A manual question is not announced to the companion.
        body = {"client": "codex", "repo_name": REPO, "message": "manual"}
        assert (await browser.post("/api/handoff", json=body)).status_code == 200
        assert await codex.tick() == ids["codex"]

    _run(scenario)


def test_simultaneous_launches_start_one_question(use_search: Callable) -> None:  # noqa: F811
    async def scenario(browser: httpx2.AsyncClient) -> None:
        _, launch_token = await _started(browser)
        replies = await asyncio.gather(*(_launch(browser, launch_token) for _ in range(5)))
        assert sorted(reply.status_code for reply in replies) == [200, 409, 409, 409, 409]
        assert len(questions._questions) == 1

    _run(scenario)


def test_companion_requests_need_the_pairing_and_companion_tokens() -> None:
    async def scenario(browser: httpx2.AsyncClient) -> None:
        companion = Companion()
        for action, body in (
            ("start", {"code": companion.code}),
            ("tick", {"companion_token": "x"}),
            ("stop", {"companion_token": "x"}),
        ):
            assert (await companion.post(action, bearer="wrong", **body)).status_code == 401
            async with _http(
                origin="https://evil.example", authorization=f"Bearer {TOKENS['codex']}"
            ) as http:
                response = await http.post(f"/api/handoff/companion/{action}", json=body)
                assert response.status_code == 403
        assert (await companion.post("start", code="short")).status_code == 422
        await companion.start()
        assert (await companion.post("start", code=Companion().code)).status_code == 409
        for action in ("tick", "stop"):
            assert (await companion.post(action, companion_token="wrong")).status_code == 404
            other_client = await companion.post(
                action, bearer=TOKENS["claude"], companion_token=companion.token
            )
            assert other_client.status_code == 404
        assert await companion.tick() is None

    _run(scenario)


def test_companion_secrets_are_not_logged(
    use_search: Callable, caplog: pytest.LogCaptureFixture  # noqa: F811
) -> None:
    caplog.set_level(logging.DEBUG)
    used: list[str] = list(TOKENS.values())

    async def scenario(browser: httpx2.AsyncClient) -> None:
        companion, launch_token = await _started(browser)
        question = await _launched(browser, launch_token)
        await _connect(browser, "codex", companion.code)
        await companion.tick()
        used.extend([companion.code, companion.token, launch_token, question["poll_token"]])

    _run(scenario)
    for secret in used:
        assert secret not in caplog.text


def test_a_restart_forgets_companions() -> None:
    companion = Companion()
    _run(lambda _: companion.start())

    async def scenario(_: httpx2.AsyncClient) -> None:
        response = await companion.post("tick", companion_token=companion.token)
        assert response.status_code == 404

    _run(scenario)
