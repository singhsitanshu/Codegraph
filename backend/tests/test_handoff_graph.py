"""End-to-end handoff test: HTTP question, MCP tools on a live graph, HTTP answer."""

import asyncio
import hashlib
import json
import re
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import httpx
import pytest
from neo4j import Driver

from app import pairing
from app.config import settings
from app.embeddings.constants import EMBEDDING_DIMENSIONS
from app.graph.writer import delete_repository_graph
from app.ingestion.graph_ingestion import rebuild_repository_graph
from app.main import app
from app.parsing.parser import CodeParser
from app.parsing.source_identity import identify_parsed_source


FILES = {
    "shop/limits.py": (
        "MAX_ITEMS = 20\n"
        "\n"
        "\n"
        "def check_limit(count):\n"
        "    if count > MAX_ITEMS:\n"
        '        raise ValueError("cart is full")\n'
    ),
    "shop/cart.py": (
        "from shop.limits import check_limit\n"
        "\n"
        "\n"
        "def add_item(items, item):\n"
        "    check_limit(len(items) + 1)\n"
        "    items.append(item)\n"
    ),
}
TOKEN = "handoff-test-token"
PAIRING = hashlib.sha256(TOKEN.encode()).hexdigest()
PROTOCOL_VERSION = "2025-06-18"
CITED_SOURCE = re.compile(
    r"\[ref (\d+)\] .*?([^\s(]+):(\d+)-(\d+)\)?, .*?The next (\d+) lines are repository code:\n"
)


async def _store_repository(repo_name: str) -> None:
    """Store ``FILES`` through real ingestion, without any model provider."""

    parser = CodeParser()
    parsed = [
        identify_parsed_source(
            await parser.parse_file(path, source.encode()),
            repository=repo_name,
            file_path=path,
        )
        for path, source in FILES.items()
    ]

    async def embed(texts: list[str]) -> list[list[float]]:
        return [[1.0] * EMBEDDING_DIMENSIONS for _ in texts]

    ingestion = "app.ingestion.graph_ingestion"
    with (
        patch(f"{ingestion}.generate_embeddings", new=embed),
        patch(f"{ingestion}.run_leiden_clustering", new=AsyncMock()),
        patch(f"{ingestion}.label_and_store_communities", new=AsyncMock()),
    ):
        await rebuild_repository_graph(parsed, repo_name, total_repo_tokens=1)


@asynccontextmanager
async def _running_app(repo_name: str) -> AsyncIterator[httpx.AsyncClient]:
    """Run the app's own lifespan around one stored repository.

    The lifespan starts the MCP session manager, so it has to run, but its
    startup deletion of every stored graph must never reach the database.
    """

    with patch("app.main.delete_all_repository_graphs", new=AsyncMock()):
        async with app.router.lifespan_context(app):
            try:
                await _store_repository(repo_name)
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app, client=("127.0.0.1", 50_000)),
                    base_url="http://127.0.0.1:8000",
                    timeout=30,
                ) as client:
                    yield client
            finally:
                await delete_repository_graph(repo_name)


async def _post_mcp(
    client: httpx.AsyncClient, message: dict[str, Any], token: str = TOKEN
) -> httpx.Response:
    return await client.post(
        "/mcp",
        json={"jsonrpc": "2.0", **message},
        headers={
            "Accept": "application/json, text/event-stream",
            "Authorization": f"Bearer {token}",
            "MCP-Protocol-Version": PROTOCOL_VERSION,
        },
    )


async def _request(
    client: httpx.AsyncClient, method: str, params: dict[str, Any]
) -> dict[str, Any]:
    """Send one JSON-RPC request and return its result, from JSON or an event stream."""

    request_id = uuid4().hex
    response = await _post_mcp(
        client, {"id": request_id, "method": method, "params": params}
    )
    assert response.status_code == 200, response.text
    if response.headers["content-type"].startswith("text/event-stream"):
        events = [
            json.loads(data)
            for line in response.text.splitlines()
            if line.startswith("data:") and (data := line[5:].strip())
        ]
    else:
        events = [response.json()]
    [reply] = [event for event in events if event.get("id") == request_id]
    assert "error" not in reply, reply
    return reply["result"]


async def _call_tool(client: httpx.AsyncClient, name: str, **arguments: Any) -> str:
    result = await _request(client, "tools/call", {"name": name, "arguments": arguments})
    text = "\n".join(
        block["text"] for block in result["content"] if block["type"] == "text"
    )
    assert not result.get("isError"), text
    return text


def _cited_sources(text: str) -> list[tuple[int, str, int, int]]:
    """Return each citation in ``text``, checking its code against ``FILES``."""

    citations = []
    for match in CITED_SOURCE.finditer(text):
        ref, start, end, count = (int(match[group]) for group in (1, 3, 4, 5))
        path = match[2]
        shown = text[match.end() :].split("\n")[:count]
        assert shown == FILES[path].split("\n")[start - 1 : end]
        citations.append((ref, path, start, end))
    return citations


def test_paired_client_answers_a_question_from_the_live_graph(
    live_neo4j: Driver, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Unlike setattr, this cannot fail with a message that prints every API key.
    monkeypatch.setitem(settings.__dict__, "ENABLE_PAID_API", False)
    monkeypatch.setattr(
        pairing, "pairing_id", lambda client: PAIRING if client == "codex" else None
    )
    monkeypatch.setattr(
        pairing,
        "authenticate",
        lambda token: ("codex", PAIRING) if token == TOKEN else None,
    )
    query_embeddings = AsyncMock(side_effect=AssertionError("provider was called"))
    monkeypatch.setattr("app.agent.hybrid.generate_embeddings", query_embeddings)
    repo_name = f"integration/handoff-{uuid4().hex}"
    message = "What happens when a cart is full?"
    answer = "`check_limit` raises `ValueError` above 20 items [ref 1]."

    async def scenario() -> None:
        async with _running_app(repo_name) as client:
            created = await client.post(
                "/api/handoff",
                json={"client": "codex", "repo_name": repo_name, "message": message},
            )
            assert created.is_success, created.text
            handoff = created.json()
            assert handoff["expires_in"] > 0
            question_id = handoff["question_id"]
            poll = {"question_id": question_id, "poll_token": handoff["poll_token"]}

            pending = await client.post("/api/handoff/poll", json=poll)
            assert pending.is_success, pending.text
            assert pending.json()["status"] != "answered"

            refused = await _post_mcp(
                client,
                {"id": 1, "method": "tools/list", "params": {}},
                token="wrong-token",
            )
            assert refused.status_code == 401

            await _request(
                client,
                "initialize",
                {
                    "protocolVersion": PROTOCOL_VERSION,
                    "capabilities": {},
                    "clientInfo": {"name": "handoff-test", "version": "1"},
                },
            )
            initialized = await _post_mcp(client, {"method": "notifications/initialized"})
            assert initialized.is_success, initialized.text
            listed = await _request(client, "tools/list", {})
            assert {tool["name"] for tool in listed["tools"]} == {
                "get_question",
                "search_code",
                "read",
                "relations",
                "submit_answer",
            }

            question = await _call_tool(client, "get_question", question_id=question_id)
            assert message in question
            assert repo_name in question

            found = await _call_tool(
                client, "search_code", question_id=question_id, queries=["check_limit"]
            )
            assert 'raise ValueError("cart is full")' in found
            opened = await _call_tool(
                client,
                "read",
                question_id=question_id,
                requests=[{"path": "shop/cart.py"}],
            )
            # Each request is stateless, but the question remembers what it opened.
            repeated = await _call_tool(
                client,
                "read",
                question_id=question_id,
                requests=[{"name": "check_limit"}],
            )
            assert "already shown in [ref 1]" in repeated
            callers = await _call_tool(
                client,
                "relations",
                question_id=question_id,
                kind="callers",
                target="check_limit",
            )
            assert "- add_item (shop/cart.py)" in callers

            await _call_tool(
                client, "submit_answer", question_id=question_id, answer=answer
            )
            answered = await client.post("/api/handoff/poll", json=poll)
            assert answered.is_success, answered.text
            result = answered.json()
            assert result["status"] == "answered"
            assert result["response"] == answer

            definitions = result["source"]["definitions"]
            citations = _cited_sources(found) + _cited_sources(opened)
            assert {path for _, path, _, _ in citations} == set(FILES)
            assert citations == [
                (ref, item["file_path"], item["start_line"], item["end_line"])
                for ref, item in enumerate(definitions, 1)
            ]
            assert result["source"]["tokens_used"] == sum(
                item["tokens"] for item in definitions
            )

    asyncio.run(scenario())

    query_embeddings.assert_not_awaited()
    with live_neo4j.session() as session:
        remaining = session.run(
            "MATCH (node {repo_name: $repo_name}) RETURN count(node) AS count",
            repo_name=repo_name,
        ).single(strict=True)
    assert remaining["count"] == 0
