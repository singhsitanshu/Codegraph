"""Tests for hybrid search against a live Neo4j, from parsed source to result."""

import asyncio
import re
from collections.abc import Awaitable, Callable, Iterator
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import pytest
from neo4j import Driver

from app.agent import hybrid
from app.agent.source_reading import SourceReading
from app.config import settings
from app.database.driver import close_neo4j_driver
from app.embeddings.constants import EMBEDDING_DIMENSIONS
from app.graph.schema import initialize_database
from app.graph.writer import delete_repository_graph
from app.ingestion.graph_ingestion import rebuild_repository_graph
from app.parsing.parser import CodeParser
from app.parsing.source_identity import identify_parsed_source
from app.tokens import count_tokens


Files = dict[str, str]
Search = Callable[..., Awaitable[str]]

SHOP: Files = {
    "shop/settings.py": 'RETRY_TIMES = 3\nRETRY_DELAY = 0.5\nDEFAULTS = {\n    "A": 1,\n    "MAX_ITEMS": 20,\n}\n',
    "shop/base.py": (
        "class Service:\n"
        "    timeout = 30\n"
        "\n"
        "    def close(self):\n"
        "        return self.timeout\n"
    ),
    "shop/__init__.py": "from shop.base import Service as Base\n",
    "shop/cart.py": (
        "from typing import overload\n"
        "\n"
        "from shop import Base\n"
        "from shop.settings import RETRY_TIMES\n"
        "\n"
        "\n"
        "class Cart(Base):\n"
        "    @overload\n"
        "    def add(self, item: int) -> int:\n"
        "        ...\n"
        "\n"
        "    @overload\n"
        "    def add(self, item: str) -> str: ...\n"
        "\n"
        "    def add(self, item):\n"
        "        for _ in range(RETRY_TIMES):\n"
        "            check_limit(self, item)\n"
        "        return item\n"
        "\n"
        "    @property\n"
        "    def total(self):\n"
        "        return self._total\n"
        "\n"
        "    @total.setter\n"
        "    def total(self, value):\n"
        "        self._total = value\n"
        "\n"
        "\n"
        "def check_limit(cart, item):\n"
        '    if cart.count > cart.config["MAX_ITEMS"]:\n'
        '        raise ValueError("cart is full")\n'
    ),
    "tests/test_cart.py": "def test_add():\n    assert 'cart is full'\n    only_here()\n",
}


def _vector(text: str) -> list[float]:
    """Embed only whether the text is about a full cart."""

    vector = [0.01] * EMBEDDING_DIMENSIONS
    vector[0 if "full" in text or "check_limit" in text else 1] = 1.0
    return vector


async def _embed(texts: list[str]) -> list[list[float]]:
    return [_vector(text) for text in texts]


@pytest.fixture(params=["words", "meaning"])
def run_search(
    live_neo4j: Driver, request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> Iterator[Callable[..., None]]:
    """Return a runner that ingests repositories and passes a search to a test body.

    Runs each test with the default search and with faked paid embeddings.
    """

    monkeypatch.setattr(settings, "ENABLE_PAID_API", request.param == "meaning")

    def run(body: Callable[[Search], Awaitable[None]], *repositories: Files) -> None:
        async def execute() -> None:
            names = [f"integration/search-{uuid4().hex}" for _ in repositories]
            parser = CodeParser()
            await initialize_database()
            try:
                for name, files in zip(names, repositories, strict=True):
                    parsed = [
                        identify_parsed_source(
                            await parser.parse_file(path, source.encode()),
                            repository=name,
                            file_path=path,
                        )
                        for path, source in files.items()
                    ]
                    with (
                        patch("app.ingestion.graph_ingestion.generate_embeddings", new=_embed),
                        patch("app.ingestion.graph_ingestion.run_leiden_clustering", new=AsyncMock()),
                        patch(
                            "app.ingestion.graph_ingestion.label_and_store_communities",
                            new=AsyncMock(),
                        ),
                    ):
                        await rebuild_repository_graph(parsed, name, total_repo_tokens=1)

                async def search(
                    *queries: str, reading: SourceReading | None = None, repository: int = 0, **options
                ) -> str:
                    reading = reading if reading is not None else SourceReading()
                    before = len(reading.definitions)
                    text = await hybrid.search_code(
                        names[repository], list(queries), reading, **options
                    )
                    assert count_tokens(text) <= hybrid.RESULT_BUDGET
                    _check_accounting(text, reading, before, repositories[repository])
                    return text

                with patch("app.agent.hybrid.generate_embeddings", new=_embed):
                    await body(search)
            finally:
                try:
                    for name in names:
                        await delete_repository_graph(name)
                finally:
                    await close_neo4j_driver()

        asyncio.run(execute())

    yield run


def _check_accounting(text: str, reading: SourceReading, before: int, files: Files) -> None:
    """Check that all code in ``text`` is cited, charged and copied exactly."""

    pieces = re.findall(
        r"\[ref (\d+)\] .*?([^\s(]+):(\d+)-(\d+)\)?, .*?The next (\d+) lines are repository code:\n",
        text,
    )
    assert [int(piece[0]) for piece in pieces] == list(
        range(before + 1, len(reading.definitions) + 1)
    )
    for reference, path, start, end, count in pieces:
        opened = reading.definitions[int(reference) - 1]
        assert (opened.file_path, opened.span.start[0], opened.span.end[0]) == (
            path, int(start), int(end),
        )
        shown = text.split(f"[ref {reference}] ")[1].split("repository code:\n")[1]
        shown = shown.split("\n")[: int(count)]
        original = files[path].split("\n")[int(start) - 1 : int(end)]
        assert len(shown) == len(original)
        # A definition can start or end within a line.
        assert all(line.strip() in whole for line, whole in zip(shown, original, strict=True))
        assert opened.tokens > 0


def test_a_name_opens_its_implementation_with_bases_and_defaults(run_search) -> None:
    async def body(search: Search) -> None:
        reading = SourceReading()
        text = await search("Cart.add", reading=reading)

        assert "class Cart(Base):" in text
        assert "for _ in range(RETRY_TIMES):" in text
        assert "RETRY_TIMES = 3" in text
        assert "-> int" not in text and "-> str" not in text
        assert "Called by this code, not opened: check_limit (shop/cart.py:29)" in text
        assert "cart is full" not in text

        again = await search("Cart.add", reading=reading)
        assert "is already shown in [ref " in again
        assert "for _ in range" not in again

    run_search(body, SHOP)


def test_accessors_of_a_property_are_opened_together(run_search) -> None:
    async def body(search: Search) -> None:
        text = await search("Cart.total")

        assert "return self._total" in text and "self._total = value" in text

    run_search(body, SHOP)


def test_an_inherited_member_is_found_through_imports(run_search) -> None:
    async def body(search: Search) -> None:
        text = await search("Cart.close", "Cart.timeout")

        assert "Cart.close is inherited: it is Service.close." in text
        assert "Cart.timeout is inherited: it is Service.timeout." in text
        assert "return self.timeout" in text and "timeout = 30" in text

    run_search(body, SHOP)


def test_an_inherited_member_is_not_guessed(run_search) -> None:
    files = {
        "a.py": "from elsewhere import Unknown\n\n\nclass Child(Unknown, Known):\n    pass\n",
        "b.py": "class Known:\n    def close(self):\n        return 1\n",
        "c.py": "class Other(Known):\n    pass\n",
    }

    async def body(search: Search) -> None:
        assert "is inherited" not in await search("Child.close", "Other.close")

    run_search(body, files)


def test_a_default_kept_in_a_mapping_is_shown(run_search) -> None:
    async def body(search: Search) -> None:
        text = await search("check_limit")

        assert '    "MAX_ITEMS": 20,' in text
        assert '"A": 1' not in text

    run_search(body, SHOP)


def test_literals_and_settings_in_any_case_are_found(run_search) -> None:
    async def body(search: Search) -> None:
        with patch("app.agent.hybrid.generate_embeddings", new=AsyncMock()) as embed:
            literal = await search('"cart is full"')
            setting = await search("retry_delay")
        embed.assert_not_awaited()

        assert 'raise ValueError("cart is full")' in literal
        assert "RETRY_DELAY = 0.5" in setting

    run_search(body, SHOP)


@pytest.mark.parametrize("run_search", ["words"], indirect=True)
def test_a_phrase_is_found_by_its_words_without_embeddings(run_search) -> None:
    async def body(search: Search) -> None:
        with patch("app.agent.hybrid.generate_embeddings", new=AsyncMock()) as embed:
            text = await search("what happens when the cart gets full")
            elsewhere = await search("what happens when the cart gets full", path="shop/base.py")
            unknown = await search("quantum chromodynamics lattice")
        embed.assert_not_awaited()

        assert "def check_limit(cart, item):" in text
        assert '"what happens when the cart gets full" has no exact match' in text
        assert "test_add" not in text
        assert "check_limit" not in elsewhere
        assert 'Nothing matches "quantum chromodynamics lattice".' in unknown

    run_search(body, SHOP)


@pytest.mark.parametrize("run_search", ["meaning"], indirect=True)
def test_only_what_is_not_in_the_source_is_searched_by_meaning(run_search) -> None:
    async def body(search: Search) -> None:
        embed = AsyncMock(side_effect=_embed)
        with patch("app.agent.hybrid.generate_embeddings", new=embed):
            text = await search("Cart.add", "what happens when it is full", "no_such_name_1")
        embed.assert_awaited_once_with(["what happens when it is full", "no_such_name_1"])

        assert "def check_limit(cart, item):" in text
        assert '"what happens when it is full" has no exact match' in text

        failing = AsyncMock(side_effect=RuntimeError("no key"))
        with patch("app.agent.hybrid.generate_embeddings", new=failing):
            text = await search("Cart.add", "what happens when it is full")
        assert "def add(self, item):" in text
        assert "Search by meaning is unavailable" in text
        assert 'Nothing matches "what happens when it is full".' in text

    run_search(body, SHOP)


def test_tests_are_left_out_unless_wanted(run_search) -> None:
    async def body(search: Search) -> None:
        text = await search("cart is full")
        assert "assert 'cart is full'" not in text
        assert "Matches in 1 test files are left out" in text

        text = await search('"only_here("')
        assert 'Nothing matches ""only_here("" outside tests.' in text
        assert "In tests: test_add (tests/test_cart.py:1-3)" in text

        for options in ({"include_tests": True}, {"path": "tests"}):
            assert "    only_here()" in await search('"only_here("', **options)

    run_search(body, SHOP)


def test_path_limits_every_kind_of_match(run_search) -> None:
    async def body(search: Search) -> None:
        text = await search("Cart", "RETRY_TIMES", "a full cart", path="./shop/settings.py")

        assert "RETRY_TIMES = 3" in text
        assert "shop/cart.py" not in text
        assert 'Nothing matches "Cart".' in text
        assert "RETRY_TIMES = 3" in await search("RETRY_TIMES", path="settings.py")
        assert "Only shop/none was searched." in await search("Cart", path="shop/none")

    run_search(body, SHOP)


def test_repositories_are_searched_apart(run_search) -> None:
    other = {"own.py": "def unrelated():\n    return 'cart is full of apples'\n"}

    async def body(search: Search) -> None:
        text = await search(
            "Cart.add", "RETRY_TIMES", '"cart is full"', "a full cart", repository=1
        )

        assert "own.py" in text
        assert "shop/" not in text

    run_search(body, SHOP, other)


def test_ambiguous_names_are_listed_without_code(run_search) -> None:
    files = {
        f"m{index}.py": f"class C{index}:\n    def run(self):\n        return {index}\n"
        for index in range(6)
    }

    async def body(search: Search) -> None:
        reading = SourceReading()
        text = await search("run", reading=reading)
        assert reading.definitions == []
        assert "C0.run (m0.py:2-3)" in text and "more" in text

        assert "return 4" in await search("C4.run")

    run_search(body, files)


def test_a_late_match_in_a_very_long_function_is_shown(run_search) -> None:
    lines = ["def work(size):", *(f"    step_{index} = size + {index}" for index in range(4_000))]
    lines[3_500] = "    needle_value = size"
    files = {"long.py": "\n".join(lines) + "\n"}

    async def body(search: Search) -> None:
        text = await search("needle_value")

        assert "def work(size):" in text
        assert "    needle_value = size" in text
        assert "long.py:1-4001" in text

    run_search(body, files)


def test_generated_code_on_one_line_is_named_but_not_shown(run_search) -> None:
    files = {
        "dist/app.js": "var needleCall = 1;" + "a=a+1;" * 20_000 + "\n",
        "src/app.js": "function start() {\n  return needleCall;\n}\n",
    }

    async def body(search: Search) -> None:
        text = await search("needleCall")

        assert "return needleCall;" in text
        assert "a=a+1;" not in text

    run_search(body, files)


def test_graph_ranking_can_be_turned_off(run_search) -> None:
    async def body(search: Search) -> None:
        assert "Called by this code" in await search("Cart.add")
        token = hybrid.graph_ranking.set(False)
        try:
            with (
                patch("app.agent.code_queries.fetch_calls_between") as between,
                patch("app.agent.code_queries.fetch_called_functions") as called,
            ):
                text = await search("Cart.add", "check_limit")
        finally:
            hybrid.graph_ranking.reset(token)

        assert "def add(self, item):" in text and "Called by this code" not in text
        between.assert_not_called()
        called.assert_not_called()

    run_search(body, SHOP)


def test_repositories_stored_without_file_text_still_answer(run_search, live_neo4j) -> None:
    async def body(search: Search) -> None:
        with live_neo4j.session() as session:
            session.run(
                "MATCH (file:File) WHERE file.repo_name STARTS WITH 'integration/search-' "
                "REMOVE file.source_text"
            ).consume()
        text = await search("Cart.add", "Cart", '"cart is full"')

        assert "for _ in range(RETRY_TIMES):" in text

    run_search(body, SHOP)


def test_blank_queries_are_refused_without_a_search() -> None:
    text = asyncio.run(hybrid.search_code("owner/repository", ["", "  "], SourceReading()))

    assert text.startswith("Give at least one name")
